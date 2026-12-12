"""Draft parts -> catalog facts: selectors -> ids, time -> weeks, amounts -> whole units."""

import difflib
from fractions import Fraction
import math

from .models import Context


# Scope: selectors -> sets of catalog ids.

ENTITY = {"products": "product", "suppliers": "supplier", "warehouses": "warehouse"}
PRODUCT_ONLY_FIELDS = {"sku", "category", "name_contains"}


def universe(catalog, dimension: str) -> dict[int, dict]:
    return {"products": catalog.products, "suppliers": catalog.suppliers, "warehouses": catalog.warehouses}[dimension]


def _norm(text: str) -> str:
    return " ".join(str(text).split()).casefold()


def _close(value: str, names: list[str]) -> tuple[str, ...]:
    by_norm = {_norm(name): name for name in names}
    return tuple(by_norm[n] for n in difflib.get_close_matches(_norm(value), list(by_norm), n=3, cutoff=0.6))


def _match(selector: dict, dimension: str, ctx: Context, path: str) -> frozenset[int] | None:
    rows, field = universe(ctx.catalog, dimension), selector["field"]
    if field in PRODUCT_ONLY_FIELDS and dimension != "products":
        ctx.fail("invalid_draft", f"I did not understand the rule: '{field}' can only select products.", path)
        return None
    attribute = {"name": "name", "sku": "sku", "category": "category", "name_contains": "name"}[field]
    entity = "category" if field == "category" else ENTITY[dimension]
    found, ok = set(), True
    for value in selector["values"]:
        wanted = _norm(value)
        if field == "name_contains":
            hits = {i for i, row in rows.items() if wanted and wanted in _norm(row[attribute])}
        else:
            hits = {i for i, row in rows.items() if _norm(row[attribute]) == wanted}
        if not hits:
            ok = False
            candidates = _close(value, sorted({str(row[attribute]) for row in rows.values()}))
            hint = f" Did you mean {', '.join(repr(c) for c in candidates)}?" if candidates else ""
            ctx.fail("name_not_found", f"I could not find a {entity} called '{value.strip()}'.{hint}", path,
                     entity={"type": entity, "name": value.strip()}, candidates=candidates)
        found |= hits
    return frozenset(found) if ok else None


def resolve_selector(selector: dict, dimension: str, ctx: Context, path: str) -> frozenset[int] | None:
    kind = selector["kind"]
    if kind == "all":
        return frozenset(universe(ctx.catalog, dimension))
    if kind == "match":
        return _match(selector, dimension, ctx, path)
    if kind == "exclude":
        base = resolve_selector(selector["base"], dimension, ctx, f"{path}.base")
        excluded = resolve_selector(selector["excluded"], dimension, ctx, f"{path}.excluded")
        return None if base is None or excluded is None else base - excluded
    if kind in ("all_of", "any_of"):
        parts = [resolve_selector(s, dimension, ctx, f"{path}.selectors[{i}]") for i, s in enumerate(selector["selectors"])]
        if any(p is None for p in parts) or not parts:
            if not parts:
                ctx.fail("invalid_draft", f"I did not understand the rule: '{kind}' has no selectors.", path)
            return None
        return frozenset.intersection(*parts) if kind == "all_of" else frozenset.union(*parts)
    ctx.fail("unsupported_rule", f"I cannot apply this kind of rule yet: selecting {dimension} by '{kind}'.", path)
    return None


def resolve_scope(scope: dict, ctx: Context, path: str = "scope") -> dict[str, frozenset[int]] | None:
    ids = {dim: resolve_selector(scope[dim], dim, ctx, f"{path}.{dim}") for dim in ENTITY}
    if any(v is None for v in ids.values()):
        return None
    for dim, selected in ids.items():
        if not selected:
            ctx.fail("empty_scope", f"The rule selects no {dim}: {describe(scope[dim], dim)}.", f"{path}.{dim}")
    return None if any(not v for v in ids.values()) else ids


def describe(selector: dict, dimension: str) -> str:
    kind = selector["kind"]
    if kind == "all":
        return f"all {dimension}"
    if kind == "match":
        values = ", ".join(v.strip() for v in selector["values"])
        return {"name": values, "sku": f"SKU {values}", "category": f"category {values}",
                "name_contains": f"{dimension} with '{values}' in the name"}[selector["field"]]
    if kind == "exclude":
        return f"{describe(selector['base'], dimension)} except {describe(selector['excluded'], dimension)}"
    if kind in ("all_of", "any_of"):
        joiner = " and " if kind == "all_of" else " or "
        return joiner.join(describe(s, dimension) for s in selector["selectors"])
    return kind


# Time: time selections -> sorted week lists.

def _in_horizon(weeks: list[int], ctx: Context, path: str) -> bool:
    first, last = ctx.catalog.weeks[0], ctx.catalog.last_week
    bad = [w for w in weeks if not first <= w <= last]
    for week in bad:
        ctx.fail("week_out_of_range", f"Week {week} is outside the planning horizon (weeks {first} to {last}).",
                 path, value=week)
    return not bad


def resolve_weeks(time: dict, ctx: Context, path: str = "time.selection") -> tuple[int, ...] | None:
    selection, horizon = time["selection"], ctx.catalog.weeks
    kind = selection["kind"]
    if kind == "planning_horizon":
        return horizon
    if kind == "weeks":
        if not selection["weeks"]:
            ctx.fail("invalid_draft", "I did not understand the rule: the list of weeks is empty.", path)
            return None
        return tuple(sorted(set(selection["weeks"]))) if _in_horizon(selection["weeks"], ctx, path) else None
    if kind == "week_range":
        start, end = selection["from_week"], selection["to_week"]
        if not _in_horizon([start, end], ctx, path):
            return None
        if start > end:
            ctx.fail("invalid_draft", f"I did not understand the rule: week {start} comes after week {end}.", path)
            return None
        return tuple(range(start, end + 1))
    if kind == "from_week":
        start = selection["from_week"]
        return tuple(w for w in horizon if w >= start) if _in_horizon([start], ctx, path) else None
    if kind == "recurrence":
        every, start = selection["every_weeks"], selection["start_week"]
        end = selection["end_week"] if selection["end_week"] is not None else horizon[-1]
        if not _in_horizon([start, end], ctx, path):
            return None
        if every < 1 or start > end:
            ctx.fail("invalid_draft", "I did not understand the rule: the week rhythm is not valid.", path)
            return None
        window = [w for w in horizon if start <= w <= end]
        hits = [w for w in window if (w - start) % every == 0]
        return tuple(hits if selection["match"] == "matching_weeks" else [w for w in window if w not in hits])
    ctx.fail("unsupported_rule", f"I cannot apply this kind of rule yet: a time selection by '{kind}'.", path)
    return None


def format_weeks(weeks) -> str:
    weeks = sorted(weeks)
    runs, start = [], None
    for i, week in enumerate(weeks):
        if start is None:
            start = week
        if i + 1 == len(weeks) or weeks[i + 1] != week + 1:
            runs.append(str(start) if start == week else f"{start}-{week}")
            start = None
    return ", ".join(runs)


# Units: amounts -> whole units with exact fractions (README: S x 91 >= N x 13-week demand).

STOCK_UNITS = {"units", "days_of_stock", "weeks_of_stock"}
DAYS_IN_HORIZON = 91


def exact(value) -> Fraction:
    return Fraction(str(value))


def stock_level(amount: dict, catalog, product: int, warehouse: int) -> Fraction:
    value = exact(amount["value"])
    if amount["unit"] == "units":
        return value
    days = value * 7 if amount["unit"] == "weeks_of_stock" else value
    return days * catalog.demand_13[product, warehouse] / DAYS_IN_HORIZON


def at_least(amount, catalog, product, warehouse) -> int:
    return math.ceil(stock_level(amount, catalog, product, warehouse))


def at_most(amount, catalog, product, warehouse) -> int:
    return math.floor(stock_level(amount, catalog, product, warehouse))


def below_threshold(operator: str, amount, catalog, product, warehouse) -> int:
    """Whole T with: stock S meets the condition  <=>  S < T."""
    level = stock_level(amount, catalog, product, warehouse)
    if operator == "<":
        return math.ceil(level)
    if operator == "<=":
        return math.floor(level) + 1
    raise ValueError(operator)


def describe_amount(amount: dict) -> str:
    value = exact(amount["value"])
    text = str(value.numerator) if value.denominator == 1 else f"{float(value):g}"
    return {"units": f"{text} units", "days_of_stock": f"{text} days of stock",
            "weeks_of_stock": f"{text} weeks of stock", "euros": f"{float(value):,.2f}".rstrip("0").rstrip(".") + " euros"}[amount["unit"]]
