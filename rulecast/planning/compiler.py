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


def _compile_spend(model: planner.Model, check: dict, data: planner.Data) -> None:
    if check["measure"] != "spend" or check.get("penalty") is not None:
        raise ValueError("Only hard purchase spend bounds are supported for sum checks.")
    operator = check["op"]
    if operator not in ("<=", ">="):
        raise ValueError(f"Unsupported spend operator {operator!r}.")

    filters = tuple(check.get(field) for field in ("suppliers", "products", "warehouses", "weeks"))
    allowed = tuple(None if values is None else set(values) for values in filters)
    terms = [
        (variable, planner.spend_price_units(data.price_in_week(supplier, product, week)),
         data.order_quantity_limit(supplier, product, warehouse, week))
        for (supplier, product, warehouse, week), variable in model.quantity.items()
        if all(values is None or value in values
               for value, values in zip((supplier, product, warehouse, week), allowed))
    ]
    if any(price < 0 for _, price, _ in terms):
        raise ValueError("A spending rule cannot use negative purchase prices.")
    maximum = sum(price * quantity_limit for _, price, quantity_limit in terms)
    limit = Fraction(str(check["value"]))
    tolerance = planner.SPEND_TOLERANCE
    scale = planner.SPEND_SCALE
    bound = (math.floor((limit + tolerance) * scale) if operator == "<="
             else math.ceil((limit - tolerance) * scale))
    if (operator == "<=" and bound >= maximum) or (operator == ">=" and bound <= 0):
        return
    if (operator == "<=" and bound < 0) or (operator == ">=" and bound > maximum):
        model.cp_model.add(False)
        return
    if maximum > cp_model.INT_MAX // 2 or any(price > cp_model.INT_MAX // 2 for _, price, _ in terms):
        raise ValueError("The scaled spending expression exceeds the CP-SAT integer range.")
    total = sum(variable * price for variable, price, _ in terms)
    model.cp_model.add(total <= bound if operator == "<=" else total >= bound)


def compile_rules(model: planner.Model, resolved_rules: Iterable["SelectedRule"], data: planner.Data) -> None:
    """Add constraints in place. Discard the model if compilation fails."""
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
                elif kind == "line_max":
                    _compile_line_max(model, check)
                elif kind == "sum":
                    _compile_spend(model, check, data)
                elif kind == "data_change" and rule.family == "data_change":
                    # The engine already applied this change to the prepared data.
                    continue
                else:
                    raise ValueError(f"Unsupported check type {kind!r}.")
            except (KeyError, TypeError, ValueError, OverflowError) as error:
                raise RuleCompilationError(selected.selection_key, str(error)) from error
