"""The checker: it tests a purchase plan and calculates its cost.

The final test uses this file. It needs only the Python standard library.
It does not solve anything. It takes the orders of a plan, calculates the
stock of each product in each week, and then checks:

1. the basic constraints of the README (lead time, minimum order quantity,
   warehouse capacity, arrival by the last week),
2. the checks of each active rule, which a test case supplies,
3. the total cost.

It knows more check types than the example cases show, and the final test
does not use all of them either.

Check one plan against the basic constraints:

    python tests/checker.py --db data/db.sqlite --plan plan.json
"""

import argparse
import copy
import json
import math
import sqlite3
from datetime import date

REMAINING_STOCK_VALUE = 0.8
MAX_MESSAGES = 5
MAX_QUANTITY = 10**9


def load_data(database_path: str) -> dict:
    connection = sqlite3.connect(f"file:{database_path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    settings = connection.execute("SELECT PlanningStart, PlanningWeeks FROM Settings").fetchone()
    planning_start = date.fromisoformat(settings["PlanningStart"])
    data = {
        "weeks": list(range(1, settings["PlanningWeeks"] + 1)),
        "planning_start": planning_start,
        "products": {
            row["Id"]: {
                "name": row["Name"], "category": row["Category"], "shelf_life_days": row["ShelfLifeDays"],
                "storage_cost": row["StorageCost"], "shortage_cost": row["ShortageCost"],
            }
            for row in connection.execute("SELECT * FROM Product")
        },
        "suppliers": {
            row["Id"]: {"name": row["Name"], "country": row["Country"], "order_cost": row["OrderCost"]}
            for row in connection.execute("SELECT * FROM Supplier")
        },
        "lanes": {
            (row["SupplierId"], row["ProductId"]): {
                "price": row["Price"], "price_by_week": {}, "lead_time_weeks": row["LeadTimeWeeks"],
                "min_order_quantity": row["MinOrderQuantity"],
            }
            for row in connection.execute("SELECT * FROM Supplier_Product")
        },
        "warehouses": {
            row["Id"]: {"name": row["Name"], "capacity": row["Capacity"], "capacity_by_week": {}}
            for row in connection.execute("SELECT * FROM Warehouse")
        },
        "demand": {
            (row["ProductId"], row["WarehouseId"], row["Week"]): row["Quantity"]
            for row in connection.execute(
                "SELECT f.ProductId, r.WarehouseId, f.Week, SUM(f.Quantity) AS Quantity "
                "FROM Forecast f JOIN Retailer r ON r.Id = f.RetailerId GROUP BY 1, 2, 3"
            )
        },
        "stock": {
            (row["ProductId"], row["WarehouseId"]): row["Quantity"] for row in connection.execute("SELECT * FROM Stock")
        },
        "open_arrivals": {},
    }
    for row in connection.execute("SELECT * FROM Purchase_Order WHERE Status = 'open'"):
        week = (date.fromisoformat(row["DeliveryDate"]) - planning_start).days // 7 + 1
        key = (row["ProductId"], row["WarehouseId"], week)
        data["open_arrivals"][key] = data["open_arrivals"].get(key, 0) + row["Quantity"]
    connection.close()
    return data


def apply_changes(data: dict, changes: dict | None) -> dict:
    """Return the data with the changes that the active rules make to it.

    Some rules change a value in the data and not the plan directly. A test
    case lists these changes. Like the check types below, the checker knows
    more kinds of changes than the test cases use.
    """
    if not changes:
        return data
    data = copy.deepcopy(data)
    for change in changes.get("lane", []):
        data["lanes"][change["supplier"], change["product"]] = {
            "price": change["price"], "price_by_week": {}, "lead_time_weeks": change["lead_time_weeks"],
            "min_order_quantity": change["min_order_quantity"],
        }
    for change in changes.get("price", []):
        lane = data["lanes"][change["supplier"], change["product"]]
        if "weeks" in change:
            for week in change["weeks"]:
                lane["price_by_week"][week] = change["price"]
        else:
            lane["price"] = change["price"]
    for change in changes.get("lead_time", []):
        data["lanes"][change["supplier"], change["product"]]["lead_time_weeks"] = change["lead_time_weeks"]
    for change in changes.get("min_order_quantity", []):
        data["lanes"][change["supplier"], change["product"]]["min_order_quantity"] = change["min_order_quantity"]
    for change in changes.get("demand", []):
        data["demand"][change["product"], change["warehouse"], change["week"]] = change["quantity"]
    for change in changes.get("capacity", []):
        data["warehouses"][change["warehouse"]]["capacity_by_week"][change["week"]] = change["capacity"]
    return data


def price_in_week(lane: dict, week: int) -> float:
    return lane["price_by_week"].get(week, lane["price"])


def capacity_in_week(warehouse: dict, week: int) -> int:
    return warehouse["capacity_by_week"].get(week, warehouse["capacity"])


def read_orders(data: dict, orders: list) -> tuple[dict, list[str]]:
    """Return {(supplier, product, warehouse, order week): quantity} and the format problems."""
    lines, problems = {}, []
    for order in orders:
        try:
            key = (int(order["SupplierId"]), int(order["ProductId"]), int(order["WarehouseId"]), int(order["OrderWeek"]))
            quantity = order["Quantity"]
        except (KeyError, TypeError, ValueError, OverflowError):
            problems.append(f"Order line is not in the plan format: {str(order)[:200]}")
            continue
        if (
            isinstance(quantity, bool) or not isinstance(quantity, (int, float))
            or (isinstance(quantity, float) and not math.isfinite(quantity))
            or not 0 < quantity <= MAX_QUANTITY or quantity != int(quantity)
        ):
            problems.append(f"Quantity must be a whole number from 1 to {MAX_QUANTITY:,}: {str(order)[:200]}")
            continue
        lines[key] = lines.get(key, 0) + int(quantity)
    return lines, problems


def basic_violations(data: dict, lines: dict) -> list[str]:
    violations = []
    last_week = data["weeks"][-1]
    for (supplier_id, product_id, warehouse_id, week), quantity in sorted(lines.items()):
        where = f"supplier {supplier_id}, product {product_id}, warehouse {warehouse_id}, week {week}"
        lane = data["lanes"].get((supplier_id, product_id))
        if lane is None:
            violations.append(f"The supplier does not deliver this product ({where}).")
        elif warehouse_id not in data["warehouses"]:
            violations.append(f"The warehouse does not exist ({where}).")
        elif week not in data["weeks"]:
            violations.append(f"The order week is outside the plan ({where}).")
        elif lane["lead_time_weeks"] is None:
            violations.append(f"The lead time is missing, so the order cannot be planned ({where}).")
        elif week + lane["lead_time_weeks"] > last_week:
            violations.append(f"The order arrives after week {last_week} ({where}).")
        elif quantity < lane["min_order_quantity"]:
            violations.append(f"{quantity} units are below the minimum order quantity {lane['min_order_quantity']} ({where}).")
    return violations


def simulate(data: dict, lines: dict) -> dict:
    """Calculate the stock and the lost sales of each product, warehouse and week."""
    new_arrivals = {}
    for (supplier_id, product_id, warehouse_id, week), quantity in lines.items():
        lane = data["lanes"].get((supplier_id, product_id))
        if lane is None or lane["lead_time_weeks"] is None:
            continue
        key = (product_id, warehouse_id, week + lane["lead_time_weeks"])
        new_arrivals[key] = new_arrivals.get(key, 0) + quantity
    start_stock, end_stock, lost_sales = {}, {}, {}
    for product_id in data["products"]:
        for warehouse_id in data["warehouses"]:
            stock = data["stock"].get((product_id, warehouse_id), 0)
            for week in data["weeks"]:
                key = (product_id, warehouse_id, week)
                stock += data["open_arrivals"].get(key, 0) + new_arrivals.get(key, 0)
                start_stock[key] = stock
                sold = min(stock, data["demand"].get(key, 0))
                lost_sales[key] = data["demand"].get(key, 0) - sold
                stock -= sold
                end_stock[key] = stock
    return {"new_arrivals": new_arrivals, "start_stock": start_stock, "end_stock": end_stock, "lost_sales": lost_sales}


def capacity_violations(data: dict, simulation: dict) -> list[str]:
    violations = []
    for warehouse_id, warehouse in data["warehouses"].items():
        for week in data["weeks"]:
            total = sum(simulation["end_stock"][product_id, warehouse_id, week] for product_id in data["products"])
            if total > capacity_in_week(warehouse, week):
                violations.append(
                    f"Warehouse {warehouse_id} holds {total} units at the end of week {week}, "
                    f"above its capacity {capacity_in_week(warehouse, week)}."
                )
    return violations


def selected_lines(lines: dict, check: dict) -> dict:
    """The order lines that a check is about. A missing filter means: all."""
    filters = [check.get("suppliers"), check.get("products"), check.get("warehouses"), check.get("weeks")]
    return {
        key: quantity for key, quantity in lines.items()
        if all(allowed is None or key[index] in allowed for index, allowed in enumerate(filters))
    }


def check_violations(data: dict, lines: dict, simulation: dict, check: dict) -> tuple[list[str], float]:
    """Return the violations of one check and the penalty cost that it adds."""
    violations, penalty_cost = [], 0.0
    kind = check["type"]
    if kind == "end_stock_min":
        for product_id, warehouse_id, week, units in check["items"]:
            stock = simulation["end_stock"][product_id, warehouse_id, week]
            if stock < units:
                violations.append(f"Product {product_id}, warehouse {warehouse_id}, end of week {week}: stock {stock} is below {units}.")
    elif kind == "start_stock_min":
        for product_id, warehouse_id, week, units in check["items"]:
            stock = simulation["start_stock"][product_id, warehouse_id, week]
            if stock < units:
                violations.append(f"Product {product_id}, warehouse {warehouse_id}, start of week {week}: stock {stock} is below {units}.")
    elif kind == "lost_sales_max":
        # The lost sales of the selected products, warehouses and weeks together. A missing filter means: all.
        filters = [check.get("products"), check.get("warehouses"), check.get("weeks")]
        lost = sum(
            units for key, units in simulation["lost_sales"].items()
            if all(allowed is None or key[index] in allowed for index, allowed in enumerate(filters))
        )
        if lost > check["value"]:
            violations.append(f"The plan loses {lost} units of sales of products {check.get('products') or 'all'}, at most {check['value']} are allowed.")
    elif kind == "start_stock_max_on_arrival":
        for product_id, warehouse_id, week, units in check["items"]:
            key = (product_id, warehouse_id, week)
            if simulation["new_arrivals"].get(key, 0) > 0 and simulation["start_stock"][key] > units:
                violations.append(
                    f"Product {product_id}, warehouse {warehouse_id}, week {week}: a new order arrives "
                    f"and the stock {simulation['start_stock'][key]} is above {units}."
                )
    elif kind == "line_max":
        for supplier_id, product_id, warehouse_id, week, maximum, unless_start_stock_below in check["items"]:
            quantity = lines.get((supplier_id, product_id, warehouse_id, week), 0)
            if quantity <= maximum:
                continue
            start_stock = simulation["start_stock"][product_id, warehouse_id, week]
            if unless_start_stock_below is not None and start_stock < unless_start_stock_below:
                continue
            violations.append(
                f"Supplier {supplier_id}, product {product_id}, warehouse {warehouse_id}, week {week}: "
                f"{quantity} units ordered, at most {maximum} allowed."
            )
    elif kind == "sum":
        selection = selected_lines(lines, check)
        if check["measure"] == "quantity":
            total = sum(selection.values())
        elif check["measure"] == "spend":
            total = sum(
                quantity * price_in_week(data["lanes"][key[0], key[1]], key[3])
                for key, quantity in selection.items() if (key[0], key[1]) in data["lanes"]
            )
        elif check["measure"] == "orders":
            total = len({(key[0], key[2], key[3]) for key in selection})
        else:
            raise ValueError(f"Unknown measure {check['measure']!r}")
        value = check["value"]
        gap = {"<=": total - value, ">=": value - total}[check["op"]]
        if gap > 1e-6:
            if check.get("penalty") is not None:
                penalty_cost = gap * check["penalty"]
            else:
                violations.append(f"The {check['measure']} total is {total:g}, but it must be {check['op']} {value:g}.")
    elif kind == "order_size_min":
        totals = {}
        for key, quantity in selected_lines(lines, check).items():
            totals[key[0], key[2], key[3]] = totals.get((key[0], key[2], key[3]), 0) + quantity
        for (supplier_id, warehouse_id, week), total in sorted(totals.items()):
            if total < check["value"]:
                violations.append(
                    f"Supplier {supplier_id}, warehouse {warehouse_id}, week {week}: the order has {total} units, "
                    f"at least {check['value']} are required."
                )
    elif kind == "stock_value_max":
        for warehouse_id, week, maximum in check["items"]:
            value = sum(
                simulation["end_stock"][int(product_id), warehouse_id, week] * unit_value
                for product_id, unit_value in check["unit_values"].items()
            )
            if value > maximum + 1e-6:
                violations.append(f"Warehouse {warehouse_id}, end of week {week}: the stock value {value:,.0f} is above {maximum:,.0f}.")
    elif kind == "cost_max":
        pass  # checked in check_plan(), because it needs the total cost
    elif kind == "multiple":
        for key, quantity in sorted(selected_lines(lines, check).items()):
            if quantity % check["multiple"]:
                violations.append(
                    f"Supplier {key[0]}, product {key[1]}, warehouse {key[2]}, week {key[3]}: "
                    f"{quantity} units are not a multiple of {check['multiple']}."
                )
    else:
        raise ValueError(f"Unknown check type {kind!r}")
    return violations, penalty_cost


def plan_cost(data: dict, lines: dict, simulation: dict) -> dict:
    last_week = data["weeks"][-1]
    purchase = sum(
        quantity * price_in_week(data["lanes"][key[0], key[1]], key[3])
        for key, quantity in lines.items() if (key[0], key[1]) in data["lanes"]
    )
    order = sum(
        data["suppliers"][supplier_id]["order_cost"]
        for supplier_id, _, _ in {(key[0], key[2], key[3]) for key in lines} if supplier_id in data["suppliers"]
    )
    storage = sum(units * data["products"][key[0]]["storage_cost"] for key, units in simulation["end_stock"].items())
    shortage = sum(units * data["products"][key[0]]["shortage_cost"] for key, units in simulation["lost_sales"].items())
    remaining_stock_value = 0.0
    for product_id in data["products"]:
        prices = [price_in_week(lane, last_week) for (_, lane_product_id), lane in data["lanes"].items() if lane_product_id == product_id]
        if prices:
            units = sum(simulation["end_stock"][product_id, warehouse_id, last_week] for warehouse_id in data["warehouses"])
            remaining_stock_value += REMAINING_STOCK_VALUE * min(prices) * units
    return {
        "purchase": purchase, "order": order, "storage": storage, "shortage": shortage,
        "remaining_stock_value": -remaining_stock_value,
    }


def check_plan(data: dict, orders: list, rules: list | None = None, data_changes: dict | None = None) -> dict:
    """Check a plan and calculate its cost.

    rules: the active rules of a test case. Each has "rule", "description" and "checks".
    data_changes: the changes that the active rules make to the data.
    """
    data = apply_changes(data, data_changes)
    lines, format_problems = read_orders(data, orders)
    simulation = simulate(data, lines)
    basic = format_problems + basic_violations(data, lines) + capacity_violations(data, simulation)
    cost_parts = plan_cost(data, lines, simulation)
    rule_results, penalty_total = {}, 0.0
    for rule in rules or []:
        violations = []
        for check in rule["checks"]:
            check_result, penalty_cost = check_violations(data, lines, simulation, check)
            violations += check_result
            penalty_total += penalty_cost
        rule_results[rule["rule"]] = {
            "obeyed": not violations, "violation_count": len(violations), "violations": violations[:MAX_MESSAGES],
        }
    cost_parts["penalties"] = penalty_total
    total_cost = sum(cost_parts.values())
    for rule in rules or []:
        for check in rule["checks"]:
            # A cost check: it uses the total cost, so it comes after all other checks.
            if check["type"] == "cost_max" and total_cost > check["value"]:
                result = rule_results[rule["rule"]]
                result["obeyed"] = False
                result["violation_count"] += 1
                result["violations"].append(
                    f"The plan costs {total_cost:,.0f} euros. A plan that uses this rule costs at most {check['value']:,.0f}."
                )
    return {
        "valid": not basic,
        "basic_violation_count": len(basic),
        "basic_violations": basic[:MAX_MESSAGES],
        "rules": rule_results,
        "all_rules_obeyed": all(result["obeyed"] for result in rule_results.values()),
        "cost": total_cost,
        "cost_parts": cost_parts,
        "lost_sales_units": sum(simulation["lost_sales"].values()),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Check a purchase plan and calculate its cost.")
    parser.add_argument("--db", default="data/db.sqlite", help="path of the database")
    parser.add_argument("--plan", default="plan.json", help="plan file with an 'orders' list")
    arguments = parser.parse_args()
    with open(arguments.plan) as handle:
        plan = json.load(handle)
    result = check_plan(load_data(arguments.db), plan["orders"])
    print("The plan obeys the basic constraints." if result["valid"] else "The plan breaks basic constraints:")
    for violation in result["basic_violations"]:
        print("  " + violation)
    print(f"Cost: {result['cost']:,.2f} euros")
    for name, value in result["cost_parts"].items():
        print(f"  {name:22} {value:14,.2f}")
    print(f"Lost sales: {result['lost_sales_units']} units")


if __name__ == "__main__":
    main()
