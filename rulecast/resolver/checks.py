"""Checks after the resolver, before anything is saved: data gaps, impossible rules, conflicts (no solver)."""

from dataclasses import replace
from fractions import Fraction
import math

from .catalog import MISSING, planner
from .models import Context, Resolution
from .resolve import resolve_rule
from .translate import exact, format_weeks

def _code(issue) -> str:
    return "data_missing" if issue.kind == MISSING else "data_implausible"


def _stored(issue) -> str:
    return "missing" if issue.value is None else f"'{issue.value}'"


# Data gaps: only values the new rule's checks read, only for the ids it resolved.

def _warehouse_gaps(rule, ctx: Context, data) -> None:
    bad = ctx.catalog.issues_of("Warehouse", "Capacity")
    for warehouse in rule.scope_ids["warehouses"]:
        weeks = {t for _, w, t, _ in rule.checks[0]["items"] if w == warehouse}
        if data is not None and weeks and all((warehouse, t) in data.capacity_by_week for t in weeks):
            continue
        if (warehouse,) in bad:
            issue, name = bad[warehouse,], ctx.catalog.warehouses[warehouse]["name"]
            ctx.fail(_code(issue), f"Warehouse {name}: the capacity is {_stored(issue)} in the data, so I cannot "
                                   "check whether this stock fits. What is the correct capacity?",
                     "Warehouse.Capacity", entity={"type": "warehouse", "name": name}, value=issue.value)


def _stock_floor_gaps(rule, ctx: Context, data) -> None:
    catalog = ctx.catalog
    for product in rule.scope_ids["products"]:
        if catalog.first_arrival[product] is not None:
            continue
        name = catalog.products[product]["name"]
        suppliers = [catalog.suppliers[s]["name"] for s, p in catalog.skipped_lanes if p == product]
        cause = (f"the lead time of {', '.join(suppliers)} is missing in the data" if suppliers
                 else "no supplier delivers it")
        ctx.fail("data_missing", f"{name}: {cause}, so I cannot tell from which week its stock can be refilled. "
                                 "What is the lead time?", "Supplier_Product.LeadTimeWeeks",
                 entity={"type": "product", "name": name}, candidates=tuple(suppliers), affected=(name,))
    _warehouse_gaps(rule, ctx, data)


def _line_cap_gaps(rule, ctx: Context, data) -> None:
    catalog, ids = ctx.catalog, rule.scope_ids
    if exact(rule.draft_rule["bound"]["amount"]["value"]) == 0 or len(ids["suppliers"]) != 1 or len(ids["products"]) != 1:
        return  # a closure, or a group of lanes: a lane without a lead time cannot be ordered anyway
    lane = (ids["suppliers"][0], ids["products"][0])
    if lane in catalog.skipped_lanes:
        supplier, product = catalog.suppliers[lane[0]]["name"], catalog.products[lane[1]]["name"]
        ctx.fail("data_missing", f"{supplier} x {product}: the lead time is missing in the data, so I cannot tell "
                                 "when an order arrives. What is the lead time?", "Supplier_Product.LeadTimeWeeks",
                 entity={"type": "supplier", "name": supplier}, affected=(product,))


def _spend_cap_gaps(rule, ctx: Context, data) -> None:
    catalog, ids = ctx.catalog, rule.scope_ids
    minimum = rule.draft_rule["bound"]["operator"] == ">="
    base = tuple(catalog.issues_of("Supplier_Product", "Price").values())
    issues = dict.fromkeys(issue for t in rule.weeks for issue in catalog.weekly_price_issues.get(t, base)
                           if issue.key not in catalog.lanes
                           or t + catalog.lanes[issue.key]["lead_time_weeks"] <= catalog.last_week)
    for issue in issues:
        supplier, product = issue.key
        if supplier in ids["suppliers"] and product in ids["products"] and (minimum or issue.kind == MISSING):
            s_name, p_name = catalog.suppliers[supplier]["name"], catalog.products[product]["name"]
            ctx.fail(_code(issue), f"{s_name} x {p_name}: the price is {_stored(issue)} in the data "
                                   f"({issue.reason}), and this spend rule depends on it. What is the correct price?",
                     "Supplier_Product.Price", entity={"type": "supplier", "name": s_name}, value=issue.value,
                     affected=(p_name,))


def _moq_gaps(rule, ctx: Context, data) -> None:
    """Multiples and minimum order sizes interact with the minimum order quantity of every lane in scope."""
    catalog, ids = ctx.catalog, rule.scope_ids
    for (supplier, product), issue in sorted(catalog.issues_of("Supplier_Product", "MinOrderQuantity").items()):
        if supplier in ids["suppliers"] and product in ids["products"]:
            s_name, p_name = catalog.suppliers[supplier]["name"], catalog.products[product]["name"]
            ctx.fail(_code(issue), f"{s_name} x {p_name}: the minimum order quantity is {_stored(issue)} in the "
                                   f"data ({issue.reason}), and this rule depends on it. What is the correct minimum "
                                   "order quantity?", "Supplier_Product.MinOrderQuantity",
                     entity={"type": "supplier", "name": s_name}, value=issue.value, affected=(p_name,))


def _missing_price_gaps(rule, ctx: Context, data) -> None:
    """A maximum on total cost reads every price; like a spend maximum, only a missing price stops it (D6)."""
    for (supplier, product), issue in sorted(ctx.catalog.issues_of("Supplier_Product", "Price").items()):
        if issue.kind == MISSING:
            s_name, p_name = ctx.catalog.suppliers[supplier]["name"], ctx.catalog.products[product]["name"]
            ctx.fail("data_missing", f"{s_name} x {p_name}: the price is missing in the data, and the total cost "
                                     "depends on it. What is the correct price?", "Supplier_Product.Price",
                     entity={"type": "supplier", "name": s_name}, affected=(p_name,))


GAPS = {"stock_floor": _stock_floor_gaps, "start_stock_floor": _stock_floor_gaps, "stock_max": _stock_floor_gaps,
        "line_cap": _line_cap_gaps, "spend_cap": _spend_cap_gaps, "line_multiple": _moq_gaps,
        "order_size_floor": _moq_gaps, "cost_cap": _missing_price_gaps}


# Impossibility without the solver.

def _minimum_spend(rule, ctx: Context, data) -> None:
    if rule.family != "spend_cap" or rule.draft_rule["bound"]["operator"] != ">=":
        return
    catalog, ids = ctx.catalog, rule.scope_ids
    most = 0
    for (s, p), lane in catalog.lanes.items():
        if s not in ids["suppliers"] or p not in ids["products"]:
            continue
        for w in ids["warehouses"]:
            for t in rule.weeks:
                arrival = t + lane["lead_time_weeks"]
                if arrival > catalog.last_week:
                    continue
                capacity = data.capacity_in_week(w, arrival) if data else catalog.warehouses[w]["capacity"]
                price = data.price_in_week(s, p, t) if data else lane["price"]
                if capacity is None or capacity < 0 or price is None or price < 0:
                    return  # Without these data we cannot prove an upper bound.
                # Catalog-only callers lack weekly demand. The horizon total is a safe upper bound.
                quantity = data.order_quantity_limit(s, p, w, t) if data else capacity + catalog.demand_13[p, w]
                most += planner.spend_price_units(price) * quantity
    most = Fraction(most, planner.SPEND_SCALE)
    wanted = exact(rule.checks[0]["value"])
    if wanted > most + planner.SPEND_TOLERANCE:
        ctx.fail("impossible_rule", f"At most {float(most):,.2f} euros can be spent on the selected order lines "
                                    f"in order weeks {format_weeks(rule.weeks)}, so a minimum of "
                                    f"{float(wanted):,.2f} euros is impossible.", "bound.amount", value=float(most))


def _floors(rules, types=("end_stock_min",)) -> dict[tuple[int, int, int], int]:
    floors = {}
    for rule in rules:
        for check in rule.checks:
            if check["type"] in types:
                for p, w, t, units in check["items"]:
                    floors[p, w, t] = max(floors.get((p, w, t), 0), units)
    return floors


def _needed(floors: dict, *more: dict) -> dict[tuple[int, int], int]:
    """Units needed per (warehouse, week): the largest floor per product over all given floor sets."""
    keys = set(floors).union(*more)
    needed = {}
    for p, w, t in keys:
        needed[w, t] = needed.get((w, t), 0) + max(f.get((p, w, t), 0) for f in (floors, *more))
    return needed


def _over(needed: dict, capacity: dict) -> dict[int, tuple[int, int]]:
    """Per warehouse over capacity: the first week with the most units needed, and those units."""
    worst = {}
    for (w, t), units in sorted(needed.items()):
        if (w, t) in capacity and units > capacity[w, t] and units > worst.get(w, (0, 0))[1]:
            worst[w] = (t, units)
    return worst


def _largest_days(rule, capacity: dict, catalog, *others: dict) -> int | None:
    """The largest whole number of days of stock for this rule that still fits next to the other floors."""
    amount = rule.draft_rule["bound"]["amount"]
    if amount["unit"] == "units":
        return None
    days = exact(amount["value"]) * (7 if amount["unit"] == "weeks_of_stock" else 1)

    def fits(n: int) -> bool:
        draft = {**rule.draft_rule, "bound": {**rule.draft_rule["bound"],
                                              "amount": {"value": n, "unit": "days_of_stock"}}}
        resolved = resolve_rule(draft, catalog)[0]
        return resolved is not None and not _over(_needed(_floors([resolved]), *others), capacity)

    low, high = -1, math.ceil(days)
    while high - low > 1:
        middle = (low + high) // 2
        low, high = (middle, high) if fits(middle) else (low, middle)
    return low if low >= 0 else None


def _capacity(resolution: Resolution, catalog, active, data) -> list:
    new = [r for r in resolution.adds if r.family == "stock_floor"]
    changes = [r for r in resolution.adds if r.family == "data_change"
               and r.draft_rule["change"]["field"] == "warehouse_capacity"] if data is not None else []
    if not new and not changes:
        return []
    bad = catalog.issues_of("Warehouse", "Capacity")
    capacity = {(w, t): row["capacity"] for w, row in catalog.warehouses.items()
                for t in catalog.weeks if (w,) not in bad}
    if data is not None:
        capacity.update(data.capacity_by_week)
    if not new:
        changed_weeks = {(w, t) for r in changes for w in r.scope_ids["warehouses"] for t in r.weeks}
        capacity = {key: limit for key, limit in capacity.items() if key in changed_weeks}
    new_floors, old_floors = _floors(new), {}
    raisers = {}  # (product, warehouse, week) -> active rules with a floor there
    for rule_id, summary, rule in active:
        for key, units in _floors([rule]).items():
            old_floors[key] = max(old_floors.get(key, 0), units)
            raisers.setdefault(key, []).append((rule_id, summary, units))
    causes = new + changes
    ctx = Context(catalog, causes[0].draft_key if len(causes) == 1 else None,
                  tuple(dict.fromkeys(ref for rule in causes for ref in rule.source_refs)))
    days_rule = [r for r in new if r.draft_rule["bound"]["amount"]["unit"] != "units"]
    others = _floors([r for r in new if r not in days_rule])
    alone, together = _needed(new_floors), _needed(new_floors, old_floors)
    impossible, conflict = _over(alone, capacity), _over(together, capacity)
    for w, (t, units) in sorted(impossible.items()):
        most = _largest_days(days_rule[0], capacity, catalog, others) if len(days_rule) == 1 else None
        name = catalog.warehouses[w]["name"]
        ctx.fail("impossible_rule", f"{name} would need {units:,} units at the end of week {t} for this rule, but "
                                    f"holds at most {capacity[w, t]:,} units."
                 + (f" At most {most} days of stock fit." if most is not None else ""), "Warehouse.Capacity",
                 entity={"type": "warehouse", "name": name},
                 value={"week": t, "needed": units, "capacity": capacity[w, t], "largest_days": most})
    for w, (t, units) in sorted(conflict.items()):
        if w in impossible:
            continue
        rules = {(rule_id, summary) for p, w2, t2 in old_floors if (w2, t2) == (w, t)
                 for rule_id, summary, floor in raisers[p, w2, t2] if floor > new_floors.get((p, w2, t2), 0)}
        rules = sorted(rules, key=lambda r: (len(r[0]), r[0]))  # R2 before R10
        most = _largest_days(days_rule[0], capacity, catalog, others, old_floors) if len(days_rule) == 1 else None
        name = catalog.warehouses[w]["name"]
        details = f" (this rule alone needs {alone.get((w, t), 0):,})." if new else "."
        ctx.fail("rule_conflict", f"Together with the active rules {', '.join(r for r, _ in rules)}, {name} would "
                                  f"need {units:,} units at the end of week {t}, but holds at most {capacity[w, t]:,} "
                                  f"units{details}"
                 + (f" At most {most} days of stock fit next to them." if most is not None else ""),
                 "Warehouse.Capacity", entity={"type": "warehouse", "name": name},
                 value={"week": t, "needed": units, "capacity": capacity[w, t], "largest_days": most},
                 candidates=tuple(f"{r}: {s}" for r, s in rules), affected=tuple(r for r, _ in rules))
    return ctx.problems


STOCK_MINIMA = ("end_stock_min", "start_stock_min")


def _maxima(rules) -> dict[tuple[int, int, int], int]:
    maxima = {}
    for rule in rules:
        for check in rule.checks:
            if check["type"] == "start_stock_max_on_arrival":
                for p, w, t, units in check["items"]:
                    maxima[p, w, t] = min(maxima.get((p, w, t), units), units)
    return maxima


def _max_below_min(resolution: Resolution, catalog, active) -> list:
    """A maximum (start stock in an arrival week) below a minimum for the same product, warehouse and week:
    start stock >= end stock >= minimum > maximum. New rules alone -> impossible_rule; with active rules ->
    rule_conflict naming them."""
    new = [(None, None, r) for r in resolution.adds]
    ctx = Context(catalog, resolution.adds[0].draft_key if len(resolution.adds) == 1 else None,
                  tuple(dict.fromkeys(ref for r in resolution.adds for ref in r.source_refs)))
    clashes = {}  # (maximum rule id, minimum rule id) -> [(p, w, t, max, min)]
    for max_id, _, max_rule in [*new, *active]:
        for min_id, _, min_rule in [*new, *active]:
            if max_id is not None and min_id is not None:
                continue  # two active rules were checked when the later one was proposed
            low, high = _floors([min_rule], STOCK_MINIMA), _maxima([max_rule])
            hits = sorted((p, w, t, high[p, w, t], low[p, w, t]) for p, w, t in set(low) & set(high)
                          if high[p, w, t] < low[p, w, t])
            if hits:
                clashes.setdefault((max_id, min_id), []).extend(hits)
    summaries = {rule_id: summary for rule_id, summary, _ in active}
    for (max_id, min_id), hits in clashes.items():
        p, w, t, high, low = hits[0]
        products = sorted({catalog.products[h[0]]["name"] for h in hits})
        example = (f"for example {catalog.products[p]['name']} in {catalog.warehouses[w]['name']}, week {t}: at most "
                   f"{high:,} units but at least {low:,} units")
        value = {"product": catalog.products[p]["name"], "week": t, "maximum": high, "minimum": low}
        if max_id is None and min_id is None:
            ctx.fail("impossible_rule", f"This change asks for a maximum stock below its own minimum stock for "
                                        f"{', '.join(products)} ({example}).", "bound.amount", value=value,
                     affected=tuple(products))
            continue
        other = max_id or min_id
        side = "maximum stock is below the minimum stock" if min_id else "minimum stock is above the maximum stock"
        ctx.fail("rule_conflict", f"This {side} of the active rule {other}: {summaries[other]} It affects "
                                  f"{', '.join(products)} ({example}). Should the active rule {other} stay, change, "
                                  "or should this rule leave these products out?", "bound.amount",
                 entity={"type": "rule", "name": other}, value=value,
                 candidates=(f"{other}: {summaries[other]}",), affected=(other,))
    return ctx.problems


def check_resolution(resolution: Resolution, catalog, kept_rules=(), *, data: planner.Data | None = None) -> Resolution:
    """Append data-gap, impossibility and conflict problems for the new rules; collects all, never stops early.

    kept_rules: the active rules the change keeps, already resolved (rulecast.message.kept_rules)."""
    active = [(r.rule_id, r.summary, r.resolved_rule) for r in kept_rules]
    problems = []
    for rule in resolution.adds:
        ctx = Context(catalog, rule.draft_key, rule.source_refs)
        GAPS.get(rule.family, lambda *_: None)(rule, ctx, data)  # data_change has no data-gap check
        _minimum_spend(rule, ctx, data)
        problems += ctx.problems
    problems += _capacity(resolution, catalog, active, data) + _max_below_min(resolution, catalog, active)
    return replace(resolution, problems=resolution.problems + tuple(problems))
