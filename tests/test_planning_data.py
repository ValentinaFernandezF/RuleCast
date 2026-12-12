"""Effective planning values, without executing the solver."""

from copy import deepcopy
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from resolver_helpers import DB, catalog, her_draft
from rulecast.resolver import resolve
from rulecast.planning import build_candidate_model, calculate_candidate
from rulecast.planning.data import load_snapshot, prepare_data, DataPreparationError
from rulecast.resolver.catalog import planner


def change(field, operation="set", value=100, weeks=None, key="change"):
    draft = her_draft("ex-15 capacity overlay")
    rule = draft["operations"][0]["rules"][0]
    rule["draft_key"] = key
    rule["time"] = {"basis": "stock_week" if field.startswith("warehouse_") else "order_week",
                    "selection": {"kind": "weeks", "weeks": weeks} if weeks else {"kind": "planning_horizon"},
                    "start_policy": "planning_start"}
    rule["scope"] = {name: {"kind": "all"} for name in ("products", "suppliers", "warehouses")}
    rule["change"] = {"field": field, "operation": operation,
                      "value" if operation == "set" else "factor": value}
    return draft


def resolved(draft):
    result = resolve(draft, catalog())
    if result.problems:
        raise AssertionError(result.problems)
    return result.adds[0]


class PlanningDataTests(unittest.TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.db = Path(self.folder.name) / "db.sqlite"
        shutil.copyfile(DB, self.db)
        self.snapshot = load_snapshot(self.db)

    def test_baseline_matches_original_loader_and_preserves_input(self):
        original = deepcopy(self.snapshot)
        result = prepare_data(self.snapshot)
        self.assertEqual(result.data, planner.load_data(str(self.db)))
        self.assertEqual(self.snapshot, original)
        self.assertEqual(result.catalog, catalog())

    def test_official_capacity_change_is_weekly_repeatable_and_removable(self):
        rule = resolved(her_draft("ex-15 capacity overlay"))
        before = self.db.read_bytes()
        for _ in range(2):
            data = prepare_data(self.snapshot, [rule]).data
            self.assertEqual([data.capacity_in_week(1, w) for w in range(6, 12)],
                             [86000, 34400, 34400, 34400, 34400, 86000])
            self.assertEqual(data.capacity_in_week(2, 8), 81000)
        self.assertEqual(prepare_data(self.snapshot).data.capacity_in_week(1, 8), 86000)
        self.assertEqual(self.db.read_bytes(), before)

    def test_same_capacity_assignment_can_coexist_but_conflicts_are_rejected(self):
        first = resolved(change("warehouse_capacity", value=50000))
        self.assertEqual(prepare_data(self.snapshot, [first, first]).data.capacity_in_week(1, 1), 50000)
        other = resolved(change("warehouse_capacity", value=60000))
        with self.assertRaisesRegex(DataPreparationError, "Conflicting"):
            prepare_data(self.snapshot, [first, other])

    def test_weekly_prices_use_original_base_and_preserve_other_weeks(self):
        rule = resolved(change("lane_price", "multiply_base_value", 1.06, weeks=[5, 6]))
        data = prepare_data(self.snapshot, [rule, rule]).data
        base = data.lanes[1, 1]["price"]
        self.assertAlmostEqual(data.price_in_week(1, 1, 5), base * 1.06)
        self.assertEqual(data.price_in_week(1, 1, 4), base)

    def test_high_precision_price_multiplier_compiles_with_a_purchase_budget(self):
        from rulecast.store import RuleStore
        store = RuleStore(str(self.db))
        store.add_pending(resolve(change("lane_price", "multiply_base_value", 1.000000000000001,
                                         weeks=[1]), catalog()))
        store.approve()
        snapshot = store.resolution_snapshot()
        active = snapshot["active_rules"]
        budget = resolve(her_draft("ex-06 purchase budget"), catalog(), active)
        candidate = calculate_candidate(snapshot, active, budget)
        self.assertEqual(candidate.prepared_data.price_in_week(1, 1, 1),
                         candidate.prepared_data.price_in_week(1, 1, 2))
        self.assertEqual(build_candidate_model(candidate).cp_model.validate(), "")

    def test_demand_changes_recalculate_stock_floor(self):
        stock = resolve(her_draft("ex-01 safety stock"), catalog())
        demand = resolve(change("warehouse_demand", "multiply_base_value", 2), catalog())
        from rulecast.resolver.models import Resolution
        proposal = Resolution(adds=stock.adds + demand.adds)
        result = calculate_candidate(self.snapshot, [], proposal)
        self.assertFalse(result.problems)
        self.assertEqual(result.stage, "data_prepared")
        stock_rule = next(r.resolved_rule for r in result.rules if r.resolved_rule.family == "stock_floor")
        self.assertNotEqual(stock_rule.checks, stock.adds[0].checks)
        self.assertEqual(result.prepared_data.demand[7, 1, 1], planner.load_data(str(self.db)).demand[7, 1, 1] * 2)

    def test_fractional_demand_is_not_silently_rounded(self):
        rule = resolved(change("warehouse_demand", value=1.5))
        with self.assertRaisesRegex(DataPreparationError, "rounding"):
            prepare_data(self.snapshot, [rule])

    def test_moq_and_lead_time_changes_require_full_horizon(self):
        rule = resolved(change("lane_min_order_quantity", value=1000))
        data = prepare_data(self.snapshot, [rule, rule]).data
        self.assertEqual(data.lanes[1, 1]["min_order_quantity"], 1000)
        issue = resolve(change("lane_lead_time_weeks", value=3, weeks=[1]), catalog())
        self.assertFalse(issue.ok)
        self.assertEqual(issue.problems[0].code, "unsupported_rule")

    def test_negative_and_nonfinite_changes_are_blocked_before_model_building(self):
        for number in (-1, float("nan"), float("inf")):
            with self.subTest(number=number):
                rule = resolved(change("warehouse_capacity", value=number))
                with self.assertRaises(DataPreparationError):
                    prepare_data(self.snapshot, [rule])

    def test_new_lane_is_available_and_does_not_change_open_orders(self):
        draft = change("supplier_product_lane")
        rule = draft["operations"][0]["rules"][0]
        s, p = next((s, p) for s in catalog().suppliers for p in catalog().products
                    if (s, p) not in catalog().lanes and (s, p) not in catalog().skipped_lanes)
        rule["scope"]["suppliers"] = {"kind": "match", "field": "name", "values": [catalog().suppliers[s]["name"]]}
        rule["scope"]["products"] = {"kind": "match", "field": "name", "values": [catalog().products[p]["name"]]}
        rule["change"] = {"field": "supplier_product_lane", "operation": "add", "price_euros": 2.5,
                          "lead_time_weeks": 3, "min_order_quantity": 100}
        result = prepare_data(self.snapshot, [resolved(draft)])
        self.assertEqual(result.data.lanes[s, p]["price"], 2.5)
        self.assertEqual(result.data.open_arrivals, planner.load_data(str(self.db)).open_arrivals)

    def test_explicit_country_fact_is_used_without_mutating_base(self):
        fact = {"field": "supplier.country", "scope": "current_case", "value": "Vietnam",
                "entities": [{"entity_type": "supplier", "name": "Mekoralis Trading"}],
                "source_refs": ["planner_message"]}
        draft = {"schema_version": "1.0", "operations": [], "unresolved": [], "data_facts": [fact]}
        proposal = resolve(draft, catalog())
        self.assertTrue(proposal.ok)
        result = calculate_candidate(self.snapshot, [], proposal)
        self.assertFalse(result.problems)
        self.assertEqual(result.prepared_data.suppliers[3]["country"], "Vietnam")
        self.assertIsNone(catalog().suppliers[3]["country"])

    def test_fact_conflicts_and_missing_evidence_are_rejected(self):
        fact = {"field": "supplier.country", "scope": "current_case", "value": "Vietnam",
                "entities": [{"entity_type": "supplier", "name": "Mekoralis Trading"}],
                "source_refs": ["planner_message"]}
        other = deepcopy(fact)
        other["value"] = "Thailand"
        with self.assertRaisesRegex(DataPreparationError, "Conflicting"):
            prepare_data(self.snapshot, confirmed_facts=[fact, other])
        fact["source_refs"] = []
        with self.assertRaises(DataPreparationError):
            prepare_data(self.snapshot, confirmed_facts=[fact])

    def test_data_change_can_be_saved_and_loaded_with_its_resolved_form(self):
        from rulecast.store import RuleStore
        store = RuleStore(str(self.db))
        proposal = resolve(her_draft("ex-15 capacity overlay"), catalog())
        store.add_pending(proposal)
        store.approve()
        snapshot = store.resolution_snapshot()
        result = calculate_candidate(snapshot, snapshot["active_rules"])
        self.assertFalse(result.problems)
        self.assertEqual(result.prepared_data.capacity_in_week(1, 8), 34400)

    def test_confirmed_lead_time_restores_the_missing_lane(self):
        fact = {"field": "lane.lead_time_weeks", "scope": "current_case", "value": 3,
                "entities": [{"entity_type": "supplier", "name": "Wiszelka Partners"},
                             {"entity_type": "product", "name": catalog().products[21]["name"]}],
                "source_refs": ["planner_message"]}
        data = prepare_data(self.snapshot, confirmed_facts=[fact]).data
        self.assertEqual(data.lanes[5, 21]["lead_time_weeks"], 3)
        self.assertEqual(data.open_arrivals, planner.load_data(str(self.db)).open_arrivals)

    def test_missing_database_does_not_create_an_empty_file(self):
        missing = self.db.parent / "missing.sqlite"
        with self.assertRaises(FileNotFoundError):
            load_snapshot(missing)
        self.assertFalse(missing.exists())

    def test_active_demand_change_refresh_can_be_saved_and_reused(self):
        from rulecast.store import RuleStore
        store = RuleStore(str(self.db))
        for draft in (her_draft("ex-01 safety stock"), change("warehouse_demand", "multiply_base_value", 2)):
            store.add_pending(resolve(draft, catalog()))
            store.approve()
        snapshot = store.resolution_snapshot()
        result = calculate_candidate(snapshot, snapshot["active_rules"])
        self.assertFalse(result.problems)
        store.refresh_resolutions(result.refreshes, expected_token=snapshot["state_token"])
        snapshot = store.resolution_snapshot()
        again = calculate_candidate(snapshot, snapshot["active_rules"])
        self.assertFalse(again.problems)
        self.assertEqual(again.refreshes, {})
        self.assertEqual(again.prepared_data, result.prepared_data)

    def test_numeric_fact_fields_and_invalid_values(self):
        cases = (
            ("lane.price", 1.95, [{"entity_type": "supplier", "name": "Castorella Alimentos"},
                                {"entity_type": "product", "name": catalog().products[27]["name"]}]),
            ("lane.min_order_quantity", 100, [{"entity_type": "supplier", "name": "Lotavana Foods"},
                                             {"entity_type": "product", "name": catalog().products[1]["name"]}]),
            ("product.shelf_life_days", 1080, [{"entity_type": "product", "name": catalog().products[29]["name"]}]),
            ("warehouse.capacity", 50000, [{"entity_type": "warehouse", "name": "Hamburg"}]),
        )
        for field, value, entities in cases:
            with self.subTest(field=field):
                fact = {"field": field, "value": value, "entities": entities,
                        "scope": "current_case", "source_refs": ["planner_message"]}
                result = prepare_data(self.snapshot, confirmed_facts=[fact])
                if field == "lane.price":
                    self.assertEqual(result.data.lanes[6, 27]["price"], 1.95)
                elif field == "lane.min_order_quantity":
                    self.assertEqual(result.data.lanes[1, 1]["min_order_quantity"], 100)
                elif field == "product.shelf_life_days":
                    self.assertEqual(result.catalog.products[29]["shelf_life_days"], 1080)
                else:
                    self.assertEqual(result.data.capacity_in_week(1, 1), 50000)
                for bad in (True, float("nan"), -1):
                    invalid = dict(fact, value=bad)
                    with self.assertRaises(DataPreparationError):
                        prepare_data(self.snapshot, confirmed_facts=[invalid])


if __name__ == "__main__":
    unittest.main()
