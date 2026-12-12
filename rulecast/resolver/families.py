"""Rule families: one draft pattern -> one checker check type (challenge/tests/checker.py)."""

from dataclasses import dataclass
from typing import Callable

from .models import Context
from .translate import STOCK_UNITS, at_least, at_most, below_threshold, describe, describe_amount, exact, format_weeks

BASES = frozenset({"order_week", "stock_week", "arrival_week"})


@dataclass(frozen=True)
class Family:
    name: str
    measures: frozenset[str]
    mode: str | None  # None: any aggregation mode
    operators: frozenset[str]
    amount_units: frozenset[str]
    bases: frozenset[str]
    build: Callable
    soft: bool = False  # the checker takes a penalty only on sum checks


def _whole(amount: dict, ctx: Context, path: str) -> int | None:
    value = exact(amount["value"])
    if value.denominator != 1 or value < 0:
        ctx.fail("invalid_draft", f"I did not understand the rule: {amount['value']} units is not a whole, "
                                  "non-negative number.", path, value=amount["value"])
        return None
    return value.numerator


def _non_negative(amount: dict, ctx: Context, path: str) -> bool:
    if exact(amount["value"]) < 0:
        ctx.fail("invalid_draft", f"I did not understand the rule: {amount['value']} is negative.", path,
                 value=amount["value"])
        return False
    return True


def _no_conditions(rule: dict, ctx: Context, family: str) -> bool:
    if rule["conditions"]:
        ctx.fail("unsupported_rule", f"I cannot apply this kind of rule yet: a condition on a {family} rule.",
                 "conditions")
        return False
    return True


def _period(rule: dict) -> str:
    selection = rule["time"]["selection"]
    return "" if selection["kind"] == "planning_horizon" else " in weeks {weeks}"


def _stock_amount(rule: dict, ctx: Context) -> bool:
    amount = rule["bound"]["amount"]
    if rule["scope"]["suppliers"]["kind"] != "all":
        ctx.fail("unsupported_rule", "I cannot apply this kind of rule yet: a stock rule limited to suppliers.",
                 "scope.suppliers")
        return False
    if not _non_negative(amount, ctx, "bound.amount"):
        return False
    return amount["unit"] != "units" or _whole(amount, ctx, "bound.amount") is not None


def _rounding(amount: dict, words: str) -> list[str]:
    if amount["unit"] == "units":
        return []
    return [f"Days of stock: S units have N days when S x 91 >= N x the 13-week forecast; whole units {words}."]


def _stock_floor(rule: dict, ids: dict, weeks: tuple, ctx: Context, start_of_week: bool = False):
    catalog, amount = ctx.catalog, rule["bound"]["amount"]
    if not _no_conditions(rule, ctx, "stock") or not _stock_amount(rule, ctx):
        return None
    items, starts, no_effect = [], {}, []
    for product in sorted(ids["products"]):
        first = catalog.first_arrival[product]
        if first is None:  # no lane with a lead time: a data gap, reported by checks.py
            continue
        product_weeks = [w for w in weeks if w >= first]
        if not product_weeks:
            no_effect.append(product)
            continue
        starts.setdefault(product_weeks[0], []).append(catalog.products[product]["name"])
        for warehouse in sorted(ids["warehouses"]):
            value = at_least(amount, catalog, product, warehouse)
            items.extend([product, warehouse, week, value] for week in product_weeks)
    if no_effect:
        names = ", ".join(catalog.products[p]["name"] for p in no_effect)
        arrivals = ", ".join(f"{catalog.products[p]['name']} from week {catalog.first_arrival[p]}" for p in no_effect)
        ctx.fail("no_effect_in_weeks",
                 f"The plan cannot change the stock of {names} in weeks {format_weeks(weeks)}: "
                 f"a new order can arrive only later ({arrivals}).",
                 "time.selection", entity={"type": "product", "name": names}, value=format_weeks(weeks))
        return None
    defaults = ["Safety stock applies from the first week a new order can arrive: " + "; ".join(
        f"week {week} for {', '.join(names)}" for week, names in sorted(starts.items())) + "."] if starts else []
    defaults += _rounding(amount, "round up for a minimum")
    if start_of_week:
        defaults.append("Stock at the start of a week is counted after that week's deliveries.")
    defaults += [f"{catalog.suppliers[s]['name']} x {catalog.products[p]['name']} has no lead time, so the first week "
                 "comes from the other suppliers." for s, p in catalog.skipped_lanes
                 if p in ids["products"] and catalog.first_arrival[p] is not None]
    summary = (f"{describe(rule['scope']['products'], 'products')}: at least {describe_amount(amount)} "
               f"at the {'start' if start_of_week else 'end'} of each week in "
               f"{describe(rule['scope']['warehouses'], 'warehouses')}"
               + _period(rule).format(weeks=format_weeks(weeks)) + ".")
    kind = "start_stock_min" if start_of_week else "end_stock_min"
    return ({"type": kind, "items": items},), tuple(defaults), summary


def _start_stock_floor(rule, ids, weeks, ctx):
    return _stock_floor(rule, ids, weeks, ctx, start_of_week=True)


def _stock_max(rule: dict, ids: dict, weeks: tuple, ctx: Context):
    catalog, amount = ctx.catalog, rule["bound"]["amount"]
    arrival = [{"kind": "only_if", "event": "new_order_arrival"}]
    if rule["conditions"] not in ([], arrival):
        ctx.fail("unsupported_rule", "I cannot apply this kind of rule yet: this condition on a maximum stock rule "
                                     "(supported: only in weeks in which a new order arrives).", "conditions")
        return None
    if not _stock_amount(rule, ctx):
        return None
    items, starts, never = [], {}, []
    for product in sorted(ids["products"]):
        first = catalog.first_arrival[product]
        product_weeks = [w for w in weeks if first is not None and w >= first]
        if not product_weeks:  # no new order can arrive in these weeks, so the maximum cannot be broken
            never.append(catalog.products[product]["name"])
            continue
        starts.setdefault(product_weeks[0], []).append(catalog.products[product]["name"])
        for warehouse in sorted(ids["warehouses"]):
            value = at_most(amount, catalog, product, warehouse)
            items.extend([product, warehouse, week, value] for week in product_weeks)
    if not items:
        ctx.fail("no_effect_in_weeks", f"No new order of {', '.join(never)} can arrive in weeks "
                                       f"{format_weeks(weeks)}, so this maximum can never apply.", "time.selection",
                 entity={"type": "product", "name": ", ".join(never)}, value=format_weeks(weeks))
        return None
    defaults = ["Maximum stock: in a week in which a new order arrives, the stock at the start of the week, after "
                "deliveries, may not be above the maximum; existing stock and open orders alone do not break it.",
                "It can apply from the first week a new order can arrive: " + "; ".join(
                    f"week {week} for {', '.join(names)}" for week, names in sorted(starts.items())) + "."]
    defaults += _rounding(amount, "round down for a maximum")
    if never:
        defaults.append(f"No new order of {', '.join(never)} can arrive in these weeks, so the maximum cannot apply "
                        "to them.")
    summary = (f"{describe(rule['scope']['products'], 'products')}: at most {describe_amount(amount)} at the start "
               f"of each week in which a new order arrives, in {describe(rule['scope']['warehouses'], 'warehouses')}"
               + _period(rule).format(weeks=format_weeks(weeks)) + ".")
    return ({"type": "start_stock_max_on_arrival", "items": items},), tuple(defaults), summary


def _unless_threshold(rule: dict, ctx: Context):
    """None, or a function (product, warehouse) -> whole T for 'exempt when start stock < T'."""
    conditions = rule["conditions"]
    if not conditions:
        return None, ""
    condition = conditions[0]
    supported = (len(conditions) == 1 and condition["kind"] == "unless" and "event" not in condition
                 and condition["measure"] == "start_stock" and condition["at"] == "order_week"
                 and condition["operator"] in ("<", "<=") and condition["amount"]["unit"] in STOCK_UNITS)
    if not supported:
        ctx.fail("unsupported_rule", "I cannot apply this kind of rule yet: this condition on an order rule "
                                     "(supported: unless the start stock in the order week is below a level).",
                 "conditions")
        return False, ""
    if not _non_negative(condition["amount"], ctx, "conditions[0].amount"):
        return False, ""
    if condition["amount"]["unit"] == "units" and _whole(condition["amount"], ctx, "conditions[0].amount") is None:
        return False, ""
    words = "below" if condition["operator"] == "<" else "at or below"
    return (lambda p, w: below_threshold(condition["operator"], condition["amount"], ctx.catalog, p, w),
            f", unless the stock at the start of the order week is {words} {describe_amount(condition['amount'])}")


def _line_cap(rule: dict, ids: dict, weeks: tuple, ctx: Context):
    catalog, amount = ctx.catalog, rule["bound"]["amount"]
    maximum = _whole(amount, ctx, "bound.amount")
    threshold, unless_text = _unless_threshold(rule, ctx)
    if maximum is None or threshold is False:
        return None
    lanes = sorted((s, p) for s, p in catalog.lanes if s in ids["suppliers"] and p in ids["products"])
    skipped = [(s, p) for s, p in catalog.skipped_lanes if s in ids["suppliers"] and p in ids["products"]]
    if not lanes and not skipped:
        ctx.fail("empty_scope", f"{describe(rule['scope']['suppliers'], 'suppliers')} delivers none of "
                                f"{describe(rule['scope']['products'], 'products')}.", "scope")
        return None
    items = []
    for supplier, product in lanes:
        lead = catalog.lanes[supplier, product]["lead_time_weeks"]
        for warehouse in sorted(ids["warehouses"]):
            limit = threshold(product, warehouse) if threshold else None
            items.extend([supplier, product, warehouse, week, maximum, limit]
                         for week in weeks if week + lead <= catalog.last_week)
    defaults = ["Order lines count in the week the order is placed.",
                f"Only order weeks from which a delivery can still arrive by week {catalog.last_week} are listed."]
    defaults += [f"{catalog.suppliers[s]['name']} x {catalog.products[p]['name']} has no lead time and cannot be "
                 "ordered, so it is left out." for s, p in skipped]
    who = (f"{describe(rule['scope']['suppliers'], 'suppliers')} for {describe(rule['scope']['products'], 'products')}"
           f" in {describe(rule['scope']['warehouses'], 'warehouses')}")
    limit_text = "No order line goes to" if maximum == 0 else f"Order lines of at most {maximum} units go to"
    summary = f"{limit_text} {who} in order weeks {format_weeks(weeks)}{unless_text}."
    return ({"type": "line_max", "items": items},), tuple(defaults), summary


def _filter(selected, everything) -> list | None:
    return None if set(selected) == set(everything) else sorted(selected)


def _filters(ids: dict, weeks: tuple, catalog, dimensions=("suppliers", "products", "warehouses")) -> dict:
    """The checker's filters (selected_lines): None means all."""
    universe = {"suppliers": catalog.suppliers, "products": catalog.products, "warehouses": catalog.warehouses}
    return {**{dim: _filter(ids[dim], universe[dim]) for dim in dimensions}, "weeks": _filter(weeks, catalog.weeks)}


def _number(amount: dict):
    value = exact(amount["value"])
    return value.numerator if value.denominator == 1 else float(value)


ORDER_WEEKS = "Orders count in the week in which they are placed, not in the week of delivery."
WORDS = {"<=": "at most", ">=": "at least", "==": "exactly"}


def _sum(rule: dict, ids: dict, weeks: tuple, ctx: Context, measure: str):
    """sum check(s) of the checker; '==' becomes a '<=' and a '>=' check; a soft rule gets the penalty."""
    bound, strength = rule["bound"], rule["strength"]
    if not _no_conditions(rule, ctx, measure) or not _non_negative(bound["amount"], ctx, "bound.amount"):
        return None
    if measure != "spend" and _whole(bound["amount"], ctx, "bound.amount") is None:
        return None
    if rule["time"]["basis"] == "arrival_week":  # the checker sums by order week
        if tuple(weeks) != tuple(ctx.catalog.weeks):
            ctx.fail("arrival_weeks", f"Do you mean the orders placed in weeks {format_weeks(weeks)}, or the "
                                      f"deliveries that arrive in weeks {format_weeks(weeks)}? I can count "
                                      "orders by the week they are placed.", "time.basis", value=format_weeks(weeks))
            return None
        ctx.notes.append(f"Every order arrives by week {ctx.catalog.last_week}, so the deliveries of the whole "
                         "horizon are the orders placed in it.")
    penalty = strength.get("penalty_euros_per_measure_unit") if strength["mode"] == "soft" else None
    if penalty is not None and penalty < 0:
        ctx.fail("invalid_draft", f"I did not understand the rule: the penalty {penalty} is negative.", "strength")
        return None
    base = {"type": "sum", "measure": measure, **_filters(ids, weeks, ctx.catalog), "value": _number(bound["amount"]),
            "penalty": penalty}
    ops = ("<=", ">=") if bound["operator"] == "==" else (bound["operator"],)
    checks = tuple({**base, "op": op} for op in ops)
    unit = {"spend": "euro", "quantity": "unit", "orders": "order"}[measure]
    soft = (f"; if not, it costs a penalty of {penalty:g} euros per {unit} of difference" if penalty is not None
            else "")
    return checks, soft


def _spend_cap(rule: dict, ids: dict, weeks: tuple, ctx: Context):
    built = _sum(rule, ids, weeks, ctx, "spend")
    if built is None:
        return None
    checks, soft = built
    defaults = ("Spend is quantity x price of the new order lines, counted in the week the order is placed; "
                "order costs and open orders are not included.",)
    summary = (f"Spend on {describe(rule['scope']['products'], 'products')} from "
               f"{describe(rule['scope']['suppliers'], 'suppliers')} for "
               f"{describe(rule['scope']['warehouses'], 'warehouses')} in order weeks {format_weeks(weeks)} is "
               f"{WORDS[rule['bound']['operator']]} {describe_amount(rule['bound']['amount'])} in total{soft}.")
    return checks, defaults, summary


def _quantity_sum(rule: dict, ids: dict, weeks: tuple, ctx: Context):
    built = _sum(rule, ids, weeks, ctx, "quantity")
    if built is None:
        return None
    checks, soft = built
    summary = (f"All orders of {describe(rule['scope']['products'], 'products')} to "
               f"{describe(rule['scope']['suppliers'], 'suppliers')} for "
               f"{describe(rule['scope']['warehouses'], 'warehouses')} in order weeks {format_weeks(weeks)} together "
               f"have {WORDS[rule['bound']['operator']]} {describe_amount(rule['bound']['amount'])}{soft}.")
    return checks, (ORDER_WEEKS,), summary


def _order_count(rule: dict, ids: dict, weeks: tuple, ctx: Context):
    built = _sum(rule, ids, weeks, ctx, "orders")
    if built is None:
        return None
    checks, soft = built
    defaults = ("An order is all products that one supplier gets for one warehouse in one week.", ORDER_WEEKS)
    summary = (f"{describe(rule['scope']['suppliers'], 'suppliers')} get {WORDS[rule['bound']['operator']]} "
               f"{_number(rule['bound']['amount'])} orders with {describe(rule['scope']['products'], 'products')} for "
               f"{describe(rule['scope']['warehouses'], 'warehouses')} in order weeks {format_weeks(weeks)}{soft}.")
    return checks, defaults, summary


def _order_size_floor(rule: dict, ids: dict, weeks: tuple, ctx: Context):
    amount = rule["bound"]["amount"]
    if not _no_conditions(rule, ctx, "order size") or (value := _whole(amount, ctx, "bound.amount")) is None:
        return None
    check = {"type": "order_size_min", **_filters(ids, weeks, ctx.catalog), "value": value}
    defaults = ("An order is all products that one supplier gets for one warehouse in one week; only the selected "
                "products count towards its size.", ORDER_WEEKS)
    summary = (f"Each order to {describe(rule['scope']['suppliers'], 'suppliers')} for "
               f"{describe(rule['scope']['warehouses'], 'warehouses')} in order weeks {format_weeks(weeks)} has at "
               f"least {value} units of {describe(rule['scope']['products'], 'products')}.")
    return (check,), defaults, summary


def _line_multiple(rule: dict, ids: dict, weeks: tuple, ctx: Context):
    amount = rule["bound"]["amount"]
    if not _no_conditions(rule, ctx, "multiple") or (value := _whole(amount, ctx, "bound.amount")) is None:
        return None
    if value == 0:
        ctx.fail("invalid_draft", "I did not understand the rule: a multiple of 0 units.", "bound.amount", value=0)
        return None
    check = {"type": "multiple", **_filters(ids, weeks, ctx.catalog), "multiple": value}
    summary = (f"Each order line to {describe(rule['scope']['suppliers'], 'suppliers')} for "
               f"{describe(rule['scope']['products'], 'products')} in "
               f"{describe(rule['scope']['warehouses'], 'warehouses')} in order weeks {format_weeks(weeks)} is a "
               f"multiple of {value} units.")
    return (check,), ("An order line is one product in an order.", ORDER_WEEKS), summary


def _lost_sales_cap(rule: dict, ids: dict, weeks: tuple, ctx: Context):
    amount = rule["bound"]["amount"]
    if rule["scope"]["suppliers"]["kind"] != "all":
        ctx.fail("unsupported_rule", "I cannot apply this kind of rule yet: lost sales limited to suppliers.",
                 "scope.suppliers")
        return None
    if not _no_conditions(rule, ctx, "lost sales") or (value := _whole(amount, ctx, "bound.amount")) is None:
        return None
    check = {"type": "lost_sales_max", **_filters(ids, weeks, ctx.catalog, ("products", "warehouses")), "value": value}
    defaults = ("Sales are lost only when the stock is empty; lost sales count in the week of the demand.",)
    summary = (f"Lost sales of {describe(rule['scope']['products'], 'products')} in "
               f"{describe(rule['scope']['warehouses'], 'warehouses')} in weeks {format_weeks(weeks)} are at most "
               f"{value} units in total.")
    return (check,), defaults, summary


def _cost_cap(rule: dict, ids: dict, weeks: tuple, ctx: Context):
    catalog = ctx.catalog
    whole_plan = all(rule["scope"][dim]["kind"] == "all" for dim in ("products", "suppliers", "warehouses"))
    if not whole_plan or tuple(weeks) != tuple(catalog.weeks):
        ctx.fail("unsupported_rule", "I cannot apply this kind of rule yet: a cost limit for part of the plan "
                                     "(supported: the total cost of the whole plan).", "scope")
        return None
    if not _no_conditions(rule, ctx, "cost") or not _non_negative(rule["bound"]["amount"], ctx, "bound.amount"):
        return None
    defaults = ("Total cost = purchase + order + storage + shortage cost + penalties - value of the remaining stock.",)
    summary = f"The total cost of the plan is at most {describe_amount(rule['bound']['amount'])}."
    return ({"type": "cost_max", "value": _number(rule["bound"]["amount"])},), defaults, summary


def _stock_value(rule: dict, ids: dict, weeks: tuple, ctx: Context):
    ctx.fail("undefined_measure", "A limit on the value of the stock needs a value per unit of each product, and "
                                  "the data does not define one. Which value per unit should count (for example a "
                                  "purchase price)?", "measure", value=rule["measure"])
    return None


STOCK, EURO, UNITS = frozenset(STOCK_UNITS), frozenset({"euros"}), frozenset({"units"})
SUM_OPS, ORDER, STOCK_WEEK = frozenset({"<=", ">=", "=="}), frozenset({"order_week"}), frozenset({"stock_week"})
ARRIVAL = frozenset({"arrival_week"})  # a maximum applies in arrival weeks; a horizon total counts the same orders

FAMILIES = (
    Family("stock_floor", frozenset({"end_stock"}), "per_product_warehouse_week", frozenset({">="}), STOCK,
           STOCK_WEEK, _stock_floor),
    Family("start_stock_floor", frozenset({"start_stock"}), "per_product_warehouse_week", frozenset({">="}), STOCK,
           STOCK_WEEK, _start_stock_floor),
    Family("stock_max", frozenset({"start_stock", "end_stock"}), "per_product_warehouse_week", frozenset({"<="}),
           STOCK, STOCK_WEEK | ARRIVAL, _stock_max),
    Family("line_cap", frozenset({"order_line_quantity"}), "per_line", frozenset({"<="}), UNITS, ORDER, _line_cap),
    Family("line_multiple", frozenset({"order_line_quantity"}), "per_line", frozenset({"multiple_of"}), UNITS, ORDER,
           _line_multiple),
    Family("order_size_floor", frozenset({"order_quantity"}), "per_order", frozenset({">="}), UNITS, ORDER,
           _order_size_floor),
    Family("spend_cap", frozenset({"purchase_spend"}), "sum", SUM_OPS, EURO, ORDER | ARRIVAL, _spend_cap, soft=True),
    Family("quantity_sum", frozenset({"quantity_sum", "order_quantity", "order_line_quantity"}), "sum", SUM_OPS,
           UNITS, ORDER | ARRIVAL, _quantity_sum, soft=True),
    Family("order_count", frozenset({"order_count"}), "sum", SUM_OPS, UNITS, ORDER | ARRIVAL, _order_count, soft=True),
    Family("lost_sales_cap", frozenset({"lost_sales"}), "sum", frozenset({"<="}), UNITS, STOCK_WEEK, _lost_sales_cap),
    Family("cost_cap", frozenset({"total_cost"}), "sum", frozenset({"<="}), EURO, BASES, _cost_cap),
    Family("stock_value", frozenset({"stock_value"}), None, frozenset({"<=", ">=", "==", "multiple_of"}),
           frozenset(STOCK_UNITS | {"euros"}), BASES, _stock_value),
)


def find_family(rule: dict) -> Family | None:
    for family in FAMILIES:
        if (rule["measure"] in family.measures and family.mode in (None, rule["aggregation"]["mode"])
                and rule["bound"]["operator"] in family.operators
                and rule["bound"]["amount"]["unit"] in family.amount_units
                and rule["time"]["basis"] in family.bases):
            return family
    return None
