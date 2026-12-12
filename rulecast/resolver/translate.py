"""Draft parts -> catalog facts: selectors -> ids, time -> weeks, amounts -> whole units."""

from datetime import date, timedelta
import difflib
from fractions import Fraction
import math

from .catalog import MISSING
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


def _sellers(catalog) -> dict[int, set[int]]:
    """product -> its suppliers, lanes without a lead time included (they still sell the product)."""
    sellers = {product: set() for product in catalog.products}
    for supplier, product in [*catalog.lanes, *catalog.skipped_lanes]:
        sellers[product].add(supplier)
    return sellers


def _country(selector: dict, dimension: str, ctx: Context, path: str) -> frozenset[int] | None:
    """Suppliers by Supplier.Country; products by the countries of their suppliers (quantifier any / all)."""
    catalog, countries = ctx.catalog, selector["countries"]
    if not countries or dimension == "warehouses":
        ctx.fail("invalid_draft", "I did not understand the rule: a country selection needs countries and selects "
                                  "suppliers or products.", path)
        return None
    wanted = {_norm(c) for c in countries}
    bad = catalog.issues_of("Supplier", "Country")
    known = {s: _norm(row["country"]) in wanted for s, row in catalog.suppliers.items() if (s,) not in bad}
    where = " or ".join(c.strip() for c in countries)
    if dimension == "suppliers":
        found, depends = {s for s, hit in known.items() if hit}, {s: [] for (s,) in bad}
    else:
        quantifier = selector["quantifier"]
        if quantifier is None:
            ctx.fail("quantifier_missing", f"Should a product count as from {where} when at least one of its "
                                           f"suppliers is in {where}, or only when all of them are?", path,
                     value=where)
            return None
        found, depends = set(), {}
        for product, suppliers in _sellers(catalog).items():
            flags = {known.get(s) for s in suppliers}  # None: country unknown
            decided = True if quantifier == "any" else False
            member = decided if decided in flags else (None if None in flags else (not decided and bool(suppliers)))
            if member:
                found.add(product)
            elif member is None:
                for supplier in suppliers - set(known):
                    depends.setdefault(supplier, []).append(catalog.products[product]["name"])
        rule = "at least one of its suppliers is" if quantifier == "any" else "all its suppliers are"
        ctx.notes.append(f"A product counts as from {where} when {rule} there (Supplier country).")
    for supplier, products in sorted(depends.items()):
        issue, name = bad[supplier,], catalog.suppliers[supplier]["name"]
        stored = "missing" if issue.value is None else f"'{issue.value}' ({issue.reason})"
        what = f"whether {', '.join(sorted(products))} count as from {where}" if products else f"whether {name} is in {where}"
        ctx.fail("data_missing" if issue.kind == MISSING else "data_implausible",
                 f"{name}: the country is {stored} in the data, so I cannot tell {what}. "
                 f"What is the correct country of {name}?", "Supplier.Country",
                 entity={"type": "supplier", "name": name}, value=issue.value, affected=tuple(sorted(products)))
    return None if depends else frozenset(found)


def resolve_selector(selector: dict, dimension: str, ctx: Context, path: str) -> frozenset[int] | None:
    kind = selector["kind"]
    if kind == "supplier_country":
        return _country(selector, dimension, ctx, path)
    if kind == "scope_of_draft":  # resolve() replaces these by the referenced rule's selector
        ctx.fail("invalid_draft", f"I did not understand the rule: it refers to rule '{selector['draft_key']}', "
                                  "which is not in this message.", path, value=selector["draft_key"])
        return None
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
    if kind == "supplier_country":
        return f"{dimension} from {' or '.join(c.strip() for c in selector['countries'])}"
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
    if kind in ("date_range", "month"):
        return _calendar(selection, ctx, path)
    ctx.fail("unsupported_rule", f"I cannot apply this kind of rule yet: a time selection by '{kind}'.", path)
    return None


def _calendar(selection: dict, ctx: Context, path: str) -> tuple[int, ...] | None:
    """README calendar: weeks run Monday to Sunday from Settings.PlanningStart; a week belongs to its Monday's month.
    A date range selects every week it touches."""
    start, horizon = date.fromisoformat(ctx.catalog.planning_start), ctx.catalog.weeks
    monday = {week: start + timedelta(weeks=week - 1) for week in horizon}
    if selection["kind"] == "month":
        year, month = selection["year"], selection["month"]
        weeks = tuple(w for w in horizon if (monday[w].year, monday[w].month) == (year, month))
        label, how = f"{year}-{month:02d}", "a week belongs to the month of its Monday"
    else:
        try:
            first, last = date.fromisoformat(selection["from_date"]), date.fromisoformat(selection["to_date"])
        except ValueError:
            ctx.fail("invalid_draft", "I did not understand the rule: the dates are not in the form YYYY-MM-DD.", path)
            return None
        if first > last:
            ctx.fail("invalid_draft", f"I did not understand the rule: {first} comes after {last}.", path)
            return None
        weeks = tuple(w for w in horizon if monday[w] <= last and first <= monday[w] + timedelta(days=6))
        label, how = f"{first} to {last}", "a week counts when any of its days is in the range"
        if weeks and (first < start or last > monday[horizon[-1]] + timedelta(days=6)):
            ctx.notes.append(f"Dates outside the planning horizon ({start} to "
                             f"{monday[horizon[-1]] + timedelta(days=6)}) are left out.")
    if not weeks:
        ctx.fail("week_out_of_range", f"{label} is outside the planning horizon (weeks {horizon[0]} to {horizon[-1]}, "
                                      f"{start} to {monday[horizon[-1]] + timedelta(days=6)}).", path, value=label)
        return None
    ctx.notes.append(f"{label} is week{'s' if len(weeks) > 1 else ''} {format_weeks(weeks)} ({how}).")
    return weeks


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
