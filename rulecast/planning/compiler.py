"""Translate resolved business rules into constraints on a fresh planner model."""

import math
from fractions import Fraction
from typing import TYPE_CHECKING, Iterable

from ortools.sat.python import cp_model

from rulecast.resolver.catalog import planner

if TYPE_CHECKING:
    from .engine import SelectedRule


class RuleCompilationError(ValueError):
    def __init__(self, selection_key: str, message: str):
        super().__init__(f"{selection_key}: {message}")
        self.selection_key = selection_key


def _compile_line_max(model: planner.Model, check: dict) -> None:
    for supplier, product, warehouse, week, maximum, threshold in check["items"]:
        key = (supplier, product, warehouse, week)
        quantity = model.quantity.get(key)
        if quantity is None:
            # The base model cannot place this order, so its quantity is zero.
            continue
        if threshold is None:
            model.cp_model.add(quantity <= maximum)
            continue

        start_stock = model.start_stock[product, warehouse, week]
        exempt = model.cp_model.new_bool_var(f"below_stock_threshold_{key}_{threshold}")
        model.cp_model.add(start_stock < threshold).only_enforce_if(exempt)
        model.cp_model.add(start_stock >= threshold).only_enforce_if(exempt.Not())
        model.cp_model.add(quantity <= maximum).only_enforce_if(exempt.Not())


def _selected(model: planner.Model, check: dict) -> dict:
    """Order lines a check selects (checker.selected_lines): None in a filter means all."""
    allowed = tuple(None if check.get(f) is None else set(check[f]) for f in ("suppliers", "products", "warehouses", "weeks"))
    return {key: variable for key, variable in model.quantity.items()
            if all(values is None or value in values for value, values in zip(key, allowed))}


def _orders(model: planner.Model, lines: dict) -> dict:
    """(supplier, warehouse, week) -> Bool that is 1 exactly when a selected line of that order is placed."""
    groups = {}
    for key in lines:
        groups.setdefault((key[0], key[2], key[3]), []).append(model.line_ordered[key])
    placed = {}
    for order, ordered in groups.items():
        placed[order] = model.cp_model.new_bool_var(f"selected_order_{order}")
        model.cp_model.add_max_equality(placed[order], ordered)
    return placed


def _compile_sum(model: planner.Model, check: dict, data: planner.Data) -> None:
    """checker 'sum': quantity, spend or orders; hard bound, or a soft one as penalty x gap in the objective."""
    operator, measure = check["op"], check["measure"]
    if operator not in ("<=", ">="):
        raise ValueError(f"Unsupported sum operator {operator!r}.")
    lines = _selected(model, check)
    if measure == "spend":
        terms = [(variable, planner.spend_price_units(data.price_in_week(s, p, t)), data.order_quantity_limit(s, p, w, t))
                 for (s, p, w, t), variable in lines.items()]
        if any(price < 0 for _, price, _ in terms):
            raise ValueError("A spending rule cannot use negative purchase prices.")
        scale = planner.SPEND_SCALE
    elif measure == "quantity":
        terms = [(variable, 1, data.order_quantity_limit(*key)) for key, variable in lines.items()]
        scale = 1
    elif measure == "orders":
        terms = [(variable, 1, 1) for variable in _orders(model, lines).values()]
        scale = 1
    else:
        raise ValueError(f"Unknown sum measure {measure!r}.")
    maximum = sum(price * limit for _, price, limit in terms)
    if maximum > cp_model.INT_MAX // 2:
        raise ValueError("The scaled sum exceeds the CP-SAT integer range.")
    limit, tolerance = Fraction(str(check["value"])), planner.SPEND_TOLERANCE
    bound = (math.floor((limit + tolerance) * scale) if operator == "<=" else math.ceil((limit - tolerance) * scale))
    total = sum(variable * price for variable, price, _ in terms)
    if check.get("penalty") is not None:  # gap in whole measure units (euros for spend), rounded up
        gap = model.cp_model.new_int_var(0, max(maximum, abs(bound)) // scale + 1, f"sum_gap_{id(check)}")
        model.cp_model.add(gap * scale >= (total - bound if operator == "<=" else bound - total))
        model.cost_terms.append(round(Fraction(str(check["penalty"])) * planner.MONEY_SCALE) * gap)
        return
    if (operator == "<=" and bound >= maximum) or (operator == ">=" and bound <= 0):
        return
    if (operator == "<=" and bound < 0) or (operator == ">=" and bound > maximum):
        model.cp_model.add(False)
        return
    model.cp_model.add(total <= bound if operator == "<=" else total >= bound)


def _compile_max_on_arrival(model: planner.Model, check: dict, data: planner.Data) -> None:
    """Start stock <= max in every week in which a new order line of that product and warehouse arrives."""
    arriving = {}
    for (s, p, w, t), ordered in model.line_ordered.items():
        arriving.setdefault((p, w, t + data.lanes[s, p]["lead_time_weeks"]), []).append(ordered)
    for product, warehouse, week, maximum in check["items"]:
        for ordered in arriving.get((product, warehouse, week), ()):
            model.cp_model.add(model.start_stock[product, warehouse, week] <= maximum).only_enforce_if(ordered)


def _compile_multiple(model: planner.Model, check: dict, data: planner.Data) -> None:
    step = check["multiple"]
    for key, variable in _selected(model, check).items():
        packs = model.cp_model.new_int_var(0, data.order_quantity_limit(*key) // step, f"packs_{key}_{step}")
        model.cp_model.add(variable == step * packs)


def _compile_order_size_min(model: planner.Model, check: dict) -> None:
    lines = _selected(model, check)
    for order, placed in _orders(model, lines).items():
        total = sum(v for (s, _, w, t), v in lines.items() if (s, w, t) == order)
        model.cp_model.add(total >= check["value"] * placed)


def _compile_lost_sales_max(model: planner.Model, check: dict) -> None:
    allowed = tuple(None if check.get(f) is None else set(check[f]) for f in ("products", "warehouses", "weeks"))
    lost = [v for key, v in model.lost_sales.items()
            if all(values is None or value in values for value, values in zip(key, allowed))]
    model.cp_model.add(sum(lost) <= check["value"])


def _compile_cost_max(model: planner.Model, check: dict) -> None:
    """After all other checks, so soft-rule penalties are part of the total (checker.check_plan)."""
    model.cp_model.add(sum(model.cost_terms) <= math.floor(Fraction(str(check["value"])) * planner.MONEY_SCALE))


def compile_rules(model: planner.Model, resolved_rules: Iterable["SelectedRule"], data: planner.Data) -> None:
    """Add constraints in place. Discard the model if compilation fails."""
    cost_checks = []
    for selected in resolved_rules:
        rule = selected.resolved_rule
        if rule is None:
            raise RuleCompilationError(selected.selection_key, "The rule has not been resolved.")
        for check in rule.checks:
            try:
                kind = check["type"]
                if kind == "end_stock_min":
                    for product, warehouse, week, minimum in check["items"]:
                        model.cp_model.add(model.end_stock[product, warehouse, week] >= minimum)
                elif kind == "start_stock_min":
                    for product, warehouse, week, minimum in check["items"]:
                        model.cp_model.add(model.start_stock[product, warehouse, week] >= minimum)
                elif kind == "start_stock_max_on_arrival":
                    _compile_max_on_arrival(model, check, data)
                elif kind == "line_max":
                    _compile_line_max(model, check)
                elif kind == "sum":
                    _compile_sum(model, check, data)
                elif kind == "multiple":
                    _compile_multiple(model, check, data)
                elif kind == "order_size_min":
                    _compile_order_size_min(model, check)
                elif kind == "lost_sales_max":
                    _compile_lost_sales_max(model, check)
                elif kind == "cost_max":
                    cost_checks.append((selected, check))
                elif kind == "data_change" and rule.family == "data_change":
                    # The engine already applied this change to the prepared data.
                    continue
                else:
                    raise ValueError(f"Unsupported check type {kind!r}.")
            except (KeyError, TypeError, ValueError, OverflowError) as error:
                raise RuleCompilationError(selected.selection_key, str(error)) from error
    for selected, check in cost_checks:
        try:
            _compile_cost_max(model, check)
        except (KeyError, TypeError, ValueError, OverflowError) as error:
            raise RuleCompilationError(selected.selection_key, str(error)) from error
