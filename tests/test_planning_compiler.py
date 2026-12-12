"""Verify that prepared rules change the solutions CP-SAT can return."""

from dataclasses import replace
from datetime import date
import unittest

from ortools.sat.python import cp_model

from rulecast.planning import (
    CandidatePreparation, RuleCompilationError, SelectedRule, build_candidate_model,
)
from rulecast.resolver.catalog import planner
from rulecast.resolver.models import ResolvedRule


def scenario(**overrides):
    data = planner.Data(
        weeks=[1, 2], planning_start=date(2027, 1, 1),
        products={1: {"storage_cost": 0, "shortage_cost": 10}},
        suppliers={1: {"order_cost": 0}, 2: {"order_cost": 0}},
        lanes={(supplier, 1): {"price": supplier, "lead_time_weeks": 1, "min_order_quantity": 1}
               for supplier in (1, 2)},
        warehouses={1: {"capacity": 10}},
        demand={(1, 1, 1): 0, (1, 1, 2): 2},
        stock={(1, 1): 0}, open_arrivals={}, lowest_price={1: 1},
    )
    return replace(data, **overrides)


def selected(key, check, origin="proposed"):
    draft = {"draft_key": key}
    rule = ResolvedRule(key, check["type"], key, {}, (), (check,), (), (), draft)
    return SelectedRule("R1" if origin == "active" else None, origin, draft, key, rule)


def candidate(data, *rules):
    return CandidatePreparation({}, rules, (), stage="data_prepared", prepared_data=data)


class PlanningCompilerTests(unittest.TestCase):
    def test_closure_redirects_orders_and_preserves_active_stock_minimum(self):
        data = scenario()
        floor = selected("floor", {"type": "end_stock_min", "items": [[1, 1, 2, 1]]}, "active")
        closure = selected("closure", {"type": "line_max", "items": [[1, 1, 1, 1, 0, None]]})

        baseline = planner.solve(build_candidate_model(candidate(data, floor)), deterministic_time=1)
        changed = planner.solve(build_candidate_model(candidate(data, floor, closure)), deterministic_time=1)

        self.assertEqual([(o["SupplierId"], o["Quantity"]) for o in baseline["orders"]], [(1, 3)])
        self.assertEqual([(o["SupplierId"], o["Quantity"]) for o in changed["orders"]], [(2, 3)])

    def test_order_can_build_safety_stock_even_with_no_demand(self):
        data = scenario(demand={(1, 1, 1): 0, (1, 1, 2): 0})
        floor = selected("floor", {"type": "end_stock_min", "items": [[1, 1, 2, 3]]})
        plan = planner.solve(build_candidate_model(candidate(data, floor)), deterministic_time=1)
        self.assertEqual([(o["SupplierId"], o["Quantity"]) for o in plan["orders"]], [(1, 3)])

    def test_exception_only_applies_strictly_below_the_start_stock_threshold(self):
        rule = selected("conditional", {"type": "line_max", "items": [[1, 1, 1, 1, 0, 2]]})
        for stock, expected in ((1, cp_model.OPTIMAL), (2, cp_model.INFEASIBLE)):
            with self.subTest(stock=stock):
                model = build_candidate_model(candidate(scenario(stock={(1, 1): stock}), rule))
                model.cp_model.add(model.quantity[1, 1, 1, 1] == 1)
                self.assertEqual(cp_model.CpSolver().solve(model.cp_model), expected)

    def test_spend_bounds_use_filtered_quantities_and_precise_weekly_prices(self):
        data = scenario(price_by_week={(1, 1, 1): 1.2345})
        for operator, limit, expected in (
            ("<=", 1.2345, cp_model.OPTIMAL),
            ("<=", 1.2344, cp_model.INFEASIBLE),
            (">=", 1.2345, cp_model.OPTIMAL),
            (">=", 1.2346, cp_model.INFEASIBLE),
        ):
            with self.subTest(operator=operator, limit=limit):
                rule = selected("budget", {"type": "sum", "measure": "spend", "suppliers": [1],
                                           "op": operator, "value": limit})
                model = build_candidate_model(candidate(data, rule))
                model.cp_model.add(model.quantity[1, 1, 1, 1] == 1)
                model.cp_model.add(model.quantity[2, 1, 1, 1] == 1)
                self.assertEqual(cp_model.CpSolver().solve(model.cp_model), expected)

    def test_base_model_consumes_price_and_capacity_overrides(self):
        data = scenario(price_by_week={(1, 1, 1): 100}, capacity_by_week={(1, 2): 0})
        plan = planner.solve(build_candidate_model(candidate(data)), deterministic_time=1)
        self.assertEqual([(o["SupplierId"], o["Quantity"]) for o in plan["orders"]], [(2, 2)])
        self.assertEqual(plan["cost"], 4)

        floor = selected("floor", {"type": "end_stock_min", "items": [[1, 1, 2, 1]]})
        model = build_candidate_model(candidate(data, floor))
        self.assertEqual(cp_model.CpSolver().solve(model.cp_model), cp_model.INFEASIBLE)

    def test_unsupported_check_identifies_the_selected_rule(self):
        rule = selected("unsupported", {"type": "multiple"})
        with self.assertRaises(RuleCompilationError) as caught:
            build_candidate_model(candidate(scenario(), rule))
        self.assertEqual(caught.exception.selection_key, "proposed:unsupported")
