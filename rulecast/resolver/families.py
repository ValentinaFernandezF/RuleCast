"""Rule families: one draft pattern -> one checker check type (challenge/tests/checker.py)."""

from dataclasses import dataclass
from typing import Callable

from .models import Context
from .translate import STOCK_UNITS, at_least, below_threshold, describe, describe_amount, exact, format_weeks


@dataclass(frozen=True)
class Family:
    name: str
    measure: str
    mode: str
    operators: frozenset[str]
    amount_units: frozenset[str]
    basis: str
    build: Callable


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


def _stock_floor(rule: dict, ids: dict, weeks: tuple, ctx: Context):
    catalog, amount = ctx.catalog, rule["bound"]["amount"]
    if rule["scope"]["suppliers"]["kind"] != "all":
        ctx.fail("unsupported_rule", "I cannot apply this kind of rule yet: a stock rule limited to suppliers.",
                 "scope.suppliers")
        return None
    if not _no_conditions(rule, ctx, "stock") or not _non_negative(amount, ctx, "bound.amount"):
        return None
    if amount["unit"] == "units" and _whole(amount, ctx, "bound.amount") is None:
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
    defaults += [f"{catalog.suppliers[s]['name']} x {catalog.products[p]['name']} has no lead time, so the first week "
                 "comes from the other suppliers." for s, p in catalog.skipped_lanes
                 if p in ids["products"] and catalog.first_arrival[p] is not None]
    summary = (f"{describe(rule['scope']['products'], 'products')}: at least {describe_amount(amount)} "
               f"at the end of each week in {describe(rule['scope']['warehouses'], 'warehouses')}"
               + _period(rule).format(weeks=format_weeks(weeks)) + ".")
    return ({"type": "end_stock_min", "items": items},), tuple(defaults), summary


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


def _spend_cap(rule: dict, ids: dict, weeks: tuple, ctx: Context):
    catalog, bound = ctx.catalog, rule["bound"]
    if not _no_conditions(rule, ctx, "spend") or not _non_negative(bound["amount"], ctx, "bound.amount"):
        return None
    value = exact(bound["amount"]["value"])
    check = {
        "type": "sum", "measure": "spend",
        "suppliers": _filter(ids["suppliers"], catalog.suppliers),
        "products": _filter(ids["products"], catalog.products),
        "warehouses": _filter(ids["warehouses"], catalog.warehouses),
        "weeks": _filter(weeks, catalog.weeks),
        "op": bound["operator"],
        "value": value.numerator if value.denominator == 1 else float(value),
        "penalty": None,
    }
    defaults = ("Spend is quantity x price of the new order lines, counted in the week the order is placed; "
                "order costs and open orders are not included.",)
    words = "at most" if bound["operator"] == "<=" else "at least"
    summary = (f"Spend on {describe(rule['scope']['products'], 'products')} from "
               f"{describe(rule['scope']['suppliers'], 'suppliers')} for "
               f"{describe(rule['scope']['warehouses'], 'warehouses')} in order weeks {format_weeks(weeks)} is "
               f"{words} {describe_amount(bound['amount'])} in total.")
    return (check,), defaults, summary


FAMILIES = (
    Family("stock_floor", "end_stock", "per_product_warehouse_week", frozenset({">="}),
           frozenset(STOCK_UNITS), "stock_week", _stock_floor),
    Family("line_cap", "order_line_quantity", "per_line", frozenset({"<="}),
           frozenset({"units"}), "order_week", _line_cap),
    Family("spend_cap", "purchase_spend", "sum", frozenset({"<=", ">="}),
           frozenset({"euros"}), "order_week", _spend_cap),
)


def find_family(rule: dict) -> Family | None:
    for family in FAMILIES:
        if (rule["measure"] == family.measure and rule["aggregation"]["mode"] == family.mode
                and rule["bound"]["operator"] in family.operators
                and rule["bound"]["amount"]["unit"] in family.amount_units
                and rule["time"]["basis"] == family.basis):
            return family
    return None
