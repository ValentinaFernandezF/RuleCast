"""Checks after the resolver: data issues, data gaps, impossible rules and capacity conflicts."""

from contextlib import closing
import math
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from resolver_helpers import DB, catalog, fixture, her_draft  # noqa: E402
from rulecast.message import kept_rules  # noqa: E402
from rulecast.resolver import Catalog, Resolution, check_resolution, resolve  # noqa: E402
from rulecast.resolver.catalog import IMPLAUSIBLE, MISSING  # noqa: E402
from rulecast.resolver.models import Removal  # noqa: E402
from rulecast.resolver.translate import at_least  # noqa: E402
from rulecast.store import StoredRule  # noqa: E402


def first_rule(draft: dict) -> dict:
    return draft["operations"][0]["rules"][0]


def floor_draft(days, products=None) -> dict:
    """'Keep N days of safety stock' for all products, or for the given categories."""
    draft = her_draft("ex-01 safety stock")
    first_rule(draft)["scope"]["products"] = (
        {"kind": "all"} if products is None else {"kind": "match", "field": "category", "values": products})
    first_rule(draft)["bound"]["amount"]["value"] = days
    return draft


def spend_draft(operator: str, value, weeks=(1, 4), excluded="Drinks") -> dict:
    draft = her_draft("ex-06 purchase budget")
    rule = first_rule(draft)
    rule["bound"] = {"operator": operator, "amount": {"value": value, "unit": "euros"}}
    rule["time"]["selection"].update(from_week=weeks[0], to_week=weeks[1])
    rule["scope"]["products"]["excluded"]["values"] = [excluded]
    return draft


def lane_cap(product: str, maximum: int) -> dict:
    draft = her_draft("ex-02 closure")
    first_rule(draft)["scope"]["products"] = {"kind": "match", "field": "name", "values": [product]}
    first_rule(draft)["bound"]["amount"]["value"] = maximum
    return draft


def active(rule_id: str, draft: dict, summary: str = "active rule") -> StoredRule:
    """An active rule as the store returns it, without a saved resolution."""
    return StoredRule(rule_id, "active", "", (), first_rule(draft), summary, (), None)


def checked(resolution, cat, active_rules=()):
    """check_resolution with the kept rules from the planner engine, as handle_message runs it."""
    kept, unresolved = kept_rules(active_rules, resolution, cat)
    return check_resolution(Resolution(resolution.adds, resolution.removes, resolution.problems + unresolved),
                            cat, kept)


def required(cat, days, products) -> dict[tuple[int, int], int]:
    """Units needed per (warehouse, week) for N days of stock, from the README definitions."""
    amount = {"value": days, "unit": "days_of_stock"}
    return {(w, t): sum(at_least(amount, cat, p, w) for p in products if cat.first_arrival[p] <= t)
            for w in cat.warehouses for t in cat.weeks}


def fits(cat, days, products) -> bool:
    return all(units <= cat.warehouses[w]["capacity"] for (w, _), units in required(cat, days, products).items())


class DatabaseCopy(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.db = Path(self.folder.name) / "db.sqlite"
        shutil.copyfile(DB, self.db)

    def tearDown(self):
        self.folder.cleanup()

    def change(self, *statements: str) -> None:
        """Run updates on the copy; the tables are rebuilt without NOT NULL / CHECK so any error can be injected."""
        with closing(sqlite3.connect(self.db)) as connection, connection:
            for table in ("Supplier_Product", "Warehouse"):
                connection.execute(f"CREATE TABLE loose AS SELECT * FROM {table}")
                connection.execute(f"DROP TABLE {table}")
                connection.execute(f"ALTER TABLE loose RENAME TO {table}")
            for statement in statements:
                connection.execute(statement)

    def issues(self) -> dict:
        return {(i.table, i.key, i.field): i.kind for i in Catalog.load(str(self.db)).issues}


class IssueDetectionTest(DatabaseCopy):
    def test_kit_data_issues_and_clean_neighbours(self):
        found = {(i.table, i.key, i.field): i.kind for i in catalog().issues}
        for key, kind in [(("Supplier", (3,), "Country"), MISSING), (("Supplier", (4,), "Country"), IMPLAUSIBLE),
                          (("Supplier_Product", (5, 21), "LeadTimeWeeks"), MISSING),
                          (("Supplier_Product", (6, 27), "Price"), IMPLAUSIBLE),
                          (("Product", (29,), "ShelfLifeDays"), IMPLAUSIBLE)]:
            self.assertEqual(found.get(key), kind, key)
        for key in [("Supplier", (1,), "Country"), ("Supplier_Product", (5, 27), "Price"),
                    ("Supplier_Product", (2, 21), "LeadTimeWeeks"), ("Product", (30,), "ShelfLifeDays")]:
            self.assertNotIn(key, found)

    def test_injected_errors(self):
        self.change("UPDATE Supplier_Product SET Price = NULL WHERE SupplierId = 1 AND ProductId = 1",
                    "UPDATE Warehouse SET Capacity = 0 WHERE Id = 2",
                    "UPDATE Supplier_Product SET Price = Price * 100 WHERE SupplierId = 1 AND ProductId = 7",
                    "UPDATE Supplier_Product SET Price = Price * 100 WHERE SupplierId = 1 AND ProductId = 2",
                    "UPDATE Supplier SET Country = 'DE' WHERE Id = 2")
        found = self.issues()
        self.assertEqual(found[("Supplier_Product", (1, 1), "Price")], MISSING)
        self.assertEqual(found[("Warehouse", (2,), "Capacity")], IMPLAUSIBLE)
        self.assertEqual(found[("Supplier_Product", (1, 7), "Price")], IMPLAUSIBLE)  # against the other lane
        self.assertEqual(found[("Supplier_Product", (1, 2), "Price")], IMPLAUSIBLE)  # only lane: category median
        self.assertEqual(found[("Supplier", (2,), "Country")], IMPLAUSIBLE)
        self.assertNotIn(("Supplier_Product", (6, 7), "Price"), found)  # the cheap lane is not the outlier


class NoFalseAlarmTest(unittest.TestCase):
    def assert_clean(self, draft: dict, label: str):
        resolution = resolve(draft, catalog())
        self.assertTrue(resolution.ok, resolution.problems)
        self.assertEqual(check_resolution(resolution, catalog()).problems, (), label)

    def test_kit_cases_raise_nothing(self):
        self.assert_clean(her_draft("ex-02 closure"), "ex-02: closure over a lane without a lead time")
        self.assert_clean(her_draft("ex-06 purchase budget"), "ex-06: spend cap over the 195 euro price")
        self.assert_clean(spend_draft("<=", 110000, (1, 6), "Personal Care"), "ex-16 T4")
        self.assert_clean(floor_draft(25), "ex-13 T2: 25 days for every product")

    def test_lane_without_lead_time_is_mentioned_in_defaults(self):
        (rule,) = resolve(floor_draft(25), catalog()).adds
        self.assertTrue(any("Wiszelka Partners x Body Lotion 250 ml has no lead time" in d
                            for d in rule.applied_defaults))


class InjectedGapTest(DatabaseCopy):
    def checked(self, draft: dict):
        cat = Catalog.load(str(self.db))
        resolution = resolve(draft, cat)
        self.assertTrue(resolution.ok, resolution.problems)
        return check_resolution(resolution, cat).problems

    def test_floor_on_product_without_any_lead_time(self):
        self.change("UPDATE Supplier_Product SET LeadTimeWeeks = NULL WHERE ProductId = 21")
        draft = fixture("ex-03.json")
        first_rule(draft)["scope"]["products"]["values"] = ["Body Lotion 250 ml"]
        (problem,) = self.checked(draft)
        self.assertEqual((problem.code, problem.reply_type), ("data_missing", "data_gap"))
        for word in ("Body Lotion 250 ml", "Brenkhof Produktion", "Wiszelka Partners", "lead time"):
            self.assertIn(word, problem.message)
        self.assertEqual(problem.affected, ("Body Lotion 250 ml",))

    def test_minimum_spend_over_price_outlier(self):
        self.change("UPDATE Supplier_Product SET Price = Price * 100 WHERE SupplierId = 1 AND ProductId = 1")
        problems = self.checked(spend_draft(">=", 1000))
        mine = [p for p in problems if p.affected == ("Coconut Chips 100 g",)]
        self.assertEqual([(p.code, p.reply_type) for p in mine], [("data_implausible", "data_gap")])
        self.assertIn("Lotavana Foods", mine[0].message)
        self.assertEqual(self.checked(spend_draft("<=", 1000)), ())

    def test_capacity_issue_is_a_gap_not_an_impossibility(self):
        self.change("UPDATE Warehouse SET Capacity = 0 WHERE Id = 2")
        (problem,) = self.checked(floor_draft(10))
        self.assertEqual((problem.code, problem.entity["name"]), ("data_implausible", "Munich"))


class LaneCapGapTest(unittest.TestCase):
    def test_cap_above_zero_on_a_lane_without_lead_time(self):
        draft = lane_cap("Body Lotion 250 ml", 100)
        resolution = resolve(draft, catalog())
        (problem,) = check_resolution(resolution, catalog()).problems
        self.assertEqual(problem.code, "data_missing")
        self.assertIn("Wiszelka Partners x Body Lotion 250 ml", problem.message)
        self.assertEqual(check_resolution(resolve(lane_cap("Body Lotion 250 ml", 0), catalog()), catalog()).problems,
                         ())


class ImpossibilityTest(unittest.TestCase):
    def test_days_for_all_products_fail_exactly_above_capacity(self):
        cat, products = catalog(), list(catalog().products)
        for days in (0, 20, 45, 50, 51, 52, 53, 54, 60, 90, 120):
            problems = check_resolution(resolve(floor_draft(days), cat), cat).problems
            self.assertEqual(bool(problems), not fits(cat, days, products), days)
            for problem in problems:
                self.assertEqual(problem.code, "impossible_rule")
                largest = problem.value["largest_days"]
                self.assertTrue(fits(cat, largest, products) and not fits(cat, largest + 1, products), days)
                self.assertIn(problem.entity["name"], problem.message)
                self.assertIn(f"{problem.value['capacity']:,}", problem.message)

    def test_ex13(self):
        cat = catalog()
        problems = check_resolution(resolve(floor_draft(90), cat), cat).problems
        self.assertEqual({(p.code, p.reply_type) for p in problems}, {("impossible_rule", "decline")})
        self.assertEqual(check_resolution(resolve(floor_draft(25), cat), cat).problems, ())

    def test_two_floors_only_together_over_capacity(self):
        cat = catalog()
        first, second = ["Snacks", "Drinks", "Pantry"], ["Personal Care", "Household"]
        ids = {"first": [p for p, r in cat.products.items() if r["category"] in first],
               "second": [p for p, r in cat.products.items() if r["category"] in second]}
        days = next(d for d in range(1, 200) if not fits(cat, d, list(cat.products)))
        self.assertTrue(fits(cat, days, ids["first"]) and fits(cat, days, ids["second"]))
        rules = [active("R1", floor_draft(days, first), "first half")]
        resolution = resolve(floor_draft(days, second), cat, rules)
        problems = checked(resolution, cat, rules).problems
        self.assertTrue(problems)
        for problem in problems:
            self.assertEqual((problem.code, problem.reply_type, problem.affected), ("rule_conflict", "question", ("R1",)))
            self.assertEqual(len(problem.candidates), 1)
            self.assertTrue(problem.candidates[0].startswith("R1: "), problem.candidates)
            self.assertIn("R1", problem.message)
        replaced = Resolution(resolution.adds, (Removal("R1", "rule_id", "first half"),))
        self.assertEqual(checked(replaced, cat, rules).problems, ())

    def test_minimum_spend_above_what_can_be_bought(self):
        cat = catalog()
        no_outlier = "Household"  # keeps the 195 euro lane out, so only the amount matters
        (problem,) = check_resolution(resolve(spend_draft(">=", 10**9, excluded=no_outlier), cat), cat).problems
        self.assertEqual((problem.code, problem.reply_type), ("impossible_rule", "decline"))
        self.assertLess(problem.value, 10**9)
        reachable = spend_draft(">=", math.floor(problem.value), excluded=no_outlier)
        self.assertEqual(check_resolution(resolve(reachable, cat), cat).problems, ())


def maximum_draft(days, products=None) -> dict:
    """'At most N days of stock in weeks with a new arrival', for all products or all except the categories."""
    draft = her_draft("ex-16 arrival-triggered maximum")
    first_rule(draft)["bound"]["amount"] = {"value": days, "unit": "days_of_stock"}
    first_rule(draft)["scope"]["products"] = {"kind": "all"} if products is None else {
        "kind": "exclude", "base": {"kind": "all"}, "excluded": {"kind": "match", "field": "category", "values": products}}
    return draft


class MaximumBelowMinimumTest(unittest.TestCase):
    def test_new_maximum_below_active_minimum(self):
        cat = catalog()
        rules = [active("R1", floor_draft(45, ["Snacks"]), "snacks keep 45 days")]
        (problem,) = checked(resolve(maximum_draft(30), cat, rules), cat, rules).problems
        self.assertEqual((problem.code, problem.reply_type, problem.affected), ("rule_conflict", "question", ("R1",)))
        self.assertTrue(problem.candidates[0].startswith("R1: ") and "45 days" in problem.message)
        self.assertLess(problem.value["maximum"], problem.value["minimum"])
        self.assertEqual(checked(resolve(maximum_draft(30, ["Snacks"]), cat, rules), cat, rules).problems, ())

    def test_new_minimum_above_active_maximum(self):
        cat = catalog()
        rules = [active("R1", maximum_draft(30), "at most 30 days")]
        (problem,) = checked(resolve(floor_draft(45, ["Snacks"]), cat, rules), cat, rules).problems
        self.assertEqual((problem.code, problem.affected), ("rule_conflict", ("R1",)))

    def test_both_in_one_message_is_impossible(self):
        cat = catalog()
        both = floor_draft(45, ["Snacks"])
        maximum = first_rule(maximum_draft(30))
        both["operations"][0]["rules"].append({**maximum, "draft_key": "maximum"})
        problems = checked(resolve(both, cat), cat).problems
        self.assertEqual({(p.code, p.reply_type) for p in problems}, {("impossible_rule", "decline")})

    def test_maximum_above_minimum_is_fine(self):
        cat = catalog()
        rules = [active("R1", floor_draft(20, ["Snacks"]), "snacks keep 20 days")]
        self.assertEqual(checked(resolve(maximum_draft(30), cat, rules), cat, rules).problems, ())


class CountryGapTest(DatabaseCopy):
    def country_draft(self, countries, quantifier="any") -> dict:
        draft = her_draft("ex-11 country correction and clarified draft; original instruction remains in context")
        draft["operations"][0]["rules"] = draft["operations"][0]["rules"][:1]
        draft["data_facts"] = []
        first_rule(draft)["scope"]["products"] = {"kind": "supplier_country", "countries": countries,
                                                  "quantifier": quantifier}
        return draft

    def test_every_country_issue_that_decides_a_product_names_supplier_and_products(self):
        cat = catalog()
        bad = cat.issues_of("Supplier", "Country")
        self.assertTrue(bad)
        clean = sorted({row["country"] for s, row in cat.suppliers.items() if (s,) not in bad})
        problems = resolve(self.country_draft(clean, "all"), cat).problems
        for (supplier,) in bad:
            name = cat.suppliers[supplier]["name"]
            (problem,) = [p for p in problems if p.entity == {"type": "supplier", "name": name}]
            self.assertEqual(problem.field, "Supplier.Country")
            sold = {cat.products[p]["name"] for s, p in [*cat.lanes, *cat.skipped_lanes] if s == supplier}
            self.assertTrue(problem.affected and set(problem.affected) <= sold)
            self.assertTrue(all(product in problem.message for product in problem.affected))

    def test_injected_code_among_full_names(self):
        cat = catalog()
        supplier, country = next((s, row["country"]) for s, row in sorted(cat.suppliers.items())
                                 if (s,) not in cat.issues_of("Supplier", "Country"))
        self.change(f"UPDATE Supplier SET Country = 'XX' WHERE Id = {supplier}")
        copy = Catalog.load(str(self.db))
        problems = resolve(self.country_draft([country]), copy).problems
        self.assertIn(("data_implausible", copy.suppliers[supplier]["name"]),
                      {(p.code, (p.entity or {}).get("name")) for p in problems})

    def test_clean_country_selects_products_of_its_suppliers(self):
        cat = catalog()
        bad = cat.issues_of("Supplier", "Country")
        country = next(row["country"] for s, row in sorted(cat.suppliers.items()) if (s,) not in bad)
        resolution = resolve(self.country_draft([country]), cat)
        sellers = {s for s, row in cat.suppliers.items() if row["country"] == country}
        expected = {p for s, p in [*cat.lanes, *cat.skipped_lanes] if s in sellers}
        if resolution.ok:
            self.assertEqual(set(resolution.adds[0].scope_ids["products"]), expected)
        else:  # products whose other suppliers have an unknown country cannot be decided
            self.assertTrue(all(p.field == "Supplier.Country" for p in resolution.problems))


if __name__ == "__main__":
    unittest.main()


class ActiveRuleTest(unittest.TestCase):
    def test_active_rule_that_no_longer_resolves_is_a_problem(self):
        cat = catalog()
        broken = her_draft("ex-01 safety stock")
        first_rule(broken)["scope"]["products"] = {"kind": "match", "field": "name", "values": ["No Such Product 1 l"]}
        stored = [active("R1", her_draft("ex-01 safety stock")), active("R2", broken)]
        new = resolve(her_draft("ex-02 closure"), cat, stored)
        kept, unresolved = kept_rules(stored, new, cat)
        self.assertEqual(kept, ())
        self.assertTrue(unresolved)
        self.assertFalse(checked(new, cat, stored).ok)
        replaced = Resolution(new.adds, (Removal("R2", "rule_id", "broken"),))
        kept, unresolved = kept_rules(stored, replaced, cat)
        self.assertEqual(([r.rule_id for r in kept], unresolved), (["R1"], ()))
