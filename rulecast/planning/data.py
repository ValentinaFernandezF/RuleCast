"""Prepare detached planning values from captured business tables."""

from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import date
from fractions import Fraction
from pathlib import Path
import math

from rulecast.resolver import Catalog
from rulecast.store import RuleStore
from rulecast.resolver.catalog import find_issues, planner


class DataPreparationError(ValueError):
    pass


@dataclass(frozen=True)
class PreparedData:
    data: planner.Data
    catalog: Catalog


def load_snapshot(database_path):
    if not Path(database_path).is_file():
        raise FileNotFoundError(database_path)
    return RuleStore(str(database_path)).resolution_snapshot()


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise DataPreparationError("Data changes require finite numeric values.")
    return Fraction(str(value))


def _price(value):
    return planner.spend_price_units(value) / planner.SPEND_SCALE


def prepare_data(snapshot, resolved_rules=(), confirmed_facts=()):
    rows = deepcopy(snapshot["catalog"] if "catalog" in snapshot else snapshot)
    suppliers = {r["Id"]: r for r in rows["Supplier"]}
    from rulecast.resolver.data_changes import resolve_fact
    fact_catalog = Catalog.from_snapshot(rows)
    corrections = {}
    for fact in confirmed_facts:
        try:
            table, ids, column, value = resolve_fact(fact, fact_catalog)
        except ValueError as error:
            raise DataPreparationError(str(error)) from error
        target = next((r for r in rows[table] if
                       ((r["SupplierId"], r["ProductId"]) if table == "Supplier_Product" else (r["Id"],)) == ids), None)
        if target is None:
            raise DataPreparationError("A confirmed fact refers to a nonexistent lane.")
        key = (table, ids, column)
        if key in corrections and corrections[key] != value:
            raise DataPreparationError("Conflicting confirmed corrections.")
        corrections[key] = value
        target[column] = value
    base_catalog = Catalog.from_snapshot(rows)
    weeks = base_catalog.weeks
    warehouses = {r["Id"]: r for r in rows["Warehouse"]}
    lanes = {(r["SupplierId"], r["ProductId"]): r for r in rows["Supplier_Product"]}
    retailers = {r["Id"]: r["WarehouseId"] for r in rows["Retailer"]}
    demand = {(p, w, t): 0 for p in base_catalog.products for w in warehouses for t in weeks}
    for r in rows["Forecast"]:
        if r["Week"] in weeks:
            demand[r["ProductId"], retailers[r["RetailerId"]], r["Week"]] += r["Quantity"]
    capacities, prices, assignments = {}, {}, {}
    base_lanes = deepcopy(lanes)

    def assign(key, value):
        if key in assignments and assignments[key] != value:
            raise DataPreparationError(f"Conflicting data changes for {key}.")
        assignments[key] = value

    changes = [r.resolved_rule if hasattr(r, "resolved_rule") else r for r in resolved_rules]
    for rule in sorted(changes, key=lambda r: r.family != "data_change" or
                       r.draft_rule.get("change", {}).get("field") != "supplier_product_lane"):
        if rule.family != "data_change":
            continue
        change = rule.draft_rule["change"]
        field, operation = change["field"], change["operation"]
        ids = rule.scope_ids
        if field == "supplier_product_lane":
            s, p = ids["suppliers"][0], ids["products"][0]
            key = (s, p)
            if key in lanes:
                raise DataPreparationError("A new supplier/product lane already exists.")
            price = _price(_number(change["price_euros"]))
            lead, minimum = _number(change["lead_time_weeks"]), _number(change["min_order_quantity"])
            if price <= 0 or lead < 1 or minimum < 1 or lead.denominator != 1 or minimum.denominator != 1:
                raise DataPreparationError("A lane needs positive price and whole positive lead time and MOQ.")
            lane = {"SupplierId": s, "ProductId": p, "Price": price,
                    "LeadTimeWeeks": int(lead), "MinOrderQuantity": int(minimum)}
            lanes[key] = lane
            base_lanes[key] = deepcopy(lane)
            rows["Supplier_Product"].append(lane)
            continue
        if operation not in {"set", "multiply_base_value"}:
            raise DataPreparationError("Unsupported numeric change operation.")
        value = _number(change["value"] if operation == "set" else change["factor"])
        if value < 0:
            raise DataPreparationError("Negative values/factors are not supported.")
        if field == "warehouse_capacity":
            targets = [(w, t) for w in ids["warehouses"] for t in rule.weeks]
            for w, t in targets:
                result = value if operation == "set" else _number(warehouses[w]["Capacity"]) * value
                result = math.floor(result)
                assign((field, w, t), result)
                capacities[w, t] = result
        elif field == "warehouse_demand":
            for p in ids["products"]:
                for w in ids["warehouses"]:
                    for t in rule.weeks:
                        result = value if operation == "set" else demand[p, w, t] * value
                        if result.denominator != 1:
                            raise DataPreparationError("Fractional demand needs an explicit rounding decision.")
                        assign((field, p, w, t), int(result))
        elif field in {"lane_price", "lane_lead_time_weeks", "lane_min_order_quantity"}:
            column = {"lane_price": "Price", "lane_lead_time_weeks": "LeadTimeWeeks",
                      "lane_min_order_quantity": "MinOrderQuantity"}[field]
            targets = [(key, lane) for key, lane in lanes.items()
                       if key[0] in ids["suppliers"] and key[1] in ids["products"]]
            if not targets:
                raise DataPreparationError("No supplier/product lane matches this change.")
            for (s, p), lane in targets:
                base = base_lanes[s, p][column]
                if operation != "set" and base is None:
                    raise DataPreparationError("Cannot multiply a missing base value.")
                result = value if operation == "set" else _number(base) * value
                if field == "lane_price":
                    result = _price(result)
                if result <= 0 or (field != "lane_price" and result.denominator != 1):
                    raise DataPreparationError("Lane values must be positive; lead time and MOQ must be whole.")
                for t in rule.weeks:
                    assign((field, s, p, t), result)
                    if field == "lane_price":
                        prices[s, p, t] = result
                if field != "lane_price":
                    lane[column] = int(result)
        else:
            raise DataPreparationError(f"Unsupported data field: {field}.")
    for key, value in assignments.items():
        if key[0] == "warehouse_demand":
            demand[key[1:]] = value
    for lane in rows["Supplier_Product"]:
        if lane["Price"] is not None:
            lane["Price"] = _price(lane["Price"])
    effective_catalog = Catalog.from_snapshot(rows)
    weekly_price_issues = {}
    for week in sorted({t for _, _, t in prices}):
        weekly_rows = [{**lane, "Price": prices.get((s, p, week), lane["Price"])}
                       for (s, p), lane in lanes.items()]
        weekly_price_issues[week] = tuple(
            issue for issue in find_issues({**rows, "Supplier_Product": weekly_rows})
            if issue.table == "Supplier_Product" and issue.field == "Price")
    effective_catalog = replace(effective_catalog, demand_13={
        (p, w): sum(demand[p, w, t] for t in weeks) for p in base_catalog.products for w in warehouses},
        weekly_price_issues=weekly_price_issues)
    products = {r["Id"]: {"name": r["Name"], "category": r["Category"],
                "storage_cost": r["StorageCost"], "shortage_cost": r["ShortageCost"]} for r in rows["Product"]}
    usable, skipped, lowest = {}, [], {}
    for (s, p), lane in lanes.items():
        final_price = prices.get((s, p, weeks[-1]), lane["Price"])
        if final_price is not None:
            lowest[p] = min(lowest.get(p, final_price), final_price)
        if lane["LeadTimeWeeks"] is None:
            skipped.append({"SupplierId": s, "ProductId": p, "reason": "lead time is missing"})
        else:
            usable[s, p] = {"price": lane["Price"], "lead_time_weeks": lane["LeadTimeWeeks"],
                            "min_order_quantity": lane["MinOrderQuantity"]}
    start = date.fromisoformat(rows["Settings"][0]["PlanningStart"])
    arrivals = {}
    for order in rows["Purchase_Order"]:
        if order["Status"] == "open":
            t = (date.fromisoformat(order["DeliveryDate"]) - start).days // 7 + 1
            key = (order["ProductId"], order["WarehouseId"], t)
            arrivals[key] = arrivals.get(key, 0) + order["Quantity"]
    data = planner.Data(list(weeks), start, products,
        {s: {"name": r["Name"], "country": r["Country"], "order_cost": r["OrderCost"]} for s, r in suppliers.items()},
        usable, {w: {"name": r["Name"], "capacity": r["Capacity"]} for w, r in warehouses.items()}, demand,
        {(r["ProductId"], r["WarehouseId"]): r["Quantity"] for r in rows["Stock"]}, arrivals,
        lowest, skipped, capacities, prices)
    return PreparedData(data, effective_catalog)
