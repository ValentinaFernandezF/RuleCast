"""The planning program: it calculates the basic purchase plan with CP-SAT.

It decides what to order, from which supplier, for which warehouse, in which
week and how much, at the lowest total cost. It knows no custom rules. You may
extend it, rewrite it or replace it.

Run it from the starter kit folder:

    python planner/planner.py --db data/db.sqlite --out plan.json

The README explains each cost and each constraint in words.
"""

import argparse
import json
import sqlite3
from dataclasses import dataclass, field
from datetime import date
from fractions import Fraction

from ortools.sat.python import cp_model

# The solver works with whole numbers, so euros are multiplied by this factor.
MONEY_SCALE = 1000
SPEND_SCALE = 1_000_000
SPEND_TOLERANCE = Fraction(1, SPEND_SCALE)
# Each unit in stock after the last week is worth this share of the lowest price.
REMAINING_STOCK_VALUE = 0.8


def spend_price_units(price: float | Fraction) -> int:
    """Convert a unit price to integer millionths of a euro."""
    return round(Fraction(str(price)) * SPEND_SCALE)


@dataclass
class Data:
    """The content of db.sqlite, in the form that the model needs."""

    weeks: list[int]
    planning_start: date
    products: dict[int, dict]
    suppliers: dict[int, dict]
    # (supplier id, product id) -> price, lead_time_weeks, min_order_quantity
    lanes: dict[tuple[int, int], dict]
    warehouses: dict[int, dict]
    # (product id, warehouse id, week) -> forecast units of all retailers of that warehouse
    demand: dict[tuple[int, int, int], int]
    # (product id, warehouse id) -> units in stock at the planning start
    stock: dict[tuple[int, int], int]
    # (product id, warehouse id, week) -> units that open orders deliver in that week
    open_arrivals: dict[tuple[int, int, int], int]
    # product id -> lowest price of the product over all its suppliers
    lowest_price: dict[int, float]
    # Supplier and product pairs that the plan cannot use, with the reason
    skipped_lanes: list[dict] = field(default_factory=list)
    capacity_by_week: dict = field(default_factory=dict)
    price_by_week: dict = field(default_factory=dict)

    def capacity_in_week(self, warehouse_id: int, week: int) -> int:
        return self.capacity_by_week.get((warehouse_id, week), self.warehouses[warehouse_id]["capacity"])

    def price_in_week(self, supplier_id: int, product_id: int, week: int) -> float:
        return self.price_by_week.get((supplier_id, product_id, week), self.lanes[supplier_id, product_id]["price"])

    def order_quantity_limit(self, supplier_id: int, product_id: int, warehouse_id: int, order_week: int) -> int:
        arrival = order_week + self.lanes[supplier_id, product_id]["lead_time_weeks"]
        # A delivery can only serve this week's demand or remain in stock.
        return self.demand[product_id, warehouse_id, arrival] + self.capacity_in_week(warehouse_id, arrival)



def load_data(database_path: str) -> Data:
    connection = sqlite3.connect(f"file:{database_path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    settings = connection.execute("SELECT PlanningStart, PlanningWeeks FROM Settings").fetchone()
    planning_start = date.fromisoformat(settings["PlanningStart"])
    weeks = list(range(1, settings["PlanningWeeks"] + 1))

    products = {
        row["Id"]: {
            "name": row["Name"],
            "category": row["Category"],
            "storage_cost": row["StorageCost"],
            "shortage_cost": row["ShortageCost"],
        }
        for row in connection.execute("SELECT * FROM Product")
    }
    suppliers = {
        row["Id"]: {"name": row["Name"], "country": row["Country"], "order_cost": row["OrderCost"]}
        for row in connection.execute("SELECT * FROM Supplier")
    }
    warehouses = {
        row["Id"]: {"name": row["Name"], "capacity": row["Capacity"]}
        for row in connection.execute("SELECT * FROM Warehouse")
    }

    lanes, skipped_lanes, lowest_price = {}, [], {}
    for row in connection.execute("SELECT * FROM Supplier_Product"):
        lowest_price[row["ProductId"]] = min(row["Price"], lowest_price.get(row["ProductId"], row["Price"]))
        if row["LeadTimeWeeks"] is None:
            # Without a lead time, nobody knows when an order arrives.
            skipped_lanes.append({
                "SupplierId": row["SupplierId"], "ProductId": row["ProductId"], "reason": "lead time is missing",
            })
            continue
        lanes[row["SupplierId"], row["ProductId"]] = {
            "price": row["Price"],
            "lead_time_weeks": row["LeadTimeWeeks"],
            "min_order_quantity": row["MinOrderQuantity"],
        }

    demand = {
        (row["ProductId"], row["WarehouseId"], row["Week"]): row["Quantity"]
        for row in connection.execute(
            "SELECT f.ProductId, r.WarehouseId, f.Week, SUM(f.Quantity) AS Quantity "
            "FROM Forecast f JOIN Retailer r ON r.Id = f.RetailerId GROUP BY 1, 2, 3"
        )
    }
    stock = {
        (row["ProductId"], row["WarehouseId"]): row["Quantity"] for row in connection.execute("SELECT * FROM Stock")
    }
    open_arrivals = {}
    for row in connection.execute("SELECT * FROM Purchase_Order WHERE Status = 'open'"):
        week = (date.fromisoformat(row["DeliveryDate"]) - planning_start).days // 7 + 1
        key = (row["ProductId"], row["WarehouseId"], week)
        open_arrivals[key] = open_arrivals.get(key, 0) + row["Quantity"]
    connection.close()
    return Data(
        weeks, planning_start, products, suppliers, lanes, warehouses, demand, stock, open_arrivals, lowest_price,
        skipped_lanes,
    )


@dataclass
class Model:
    """The CP-SAT model and its variables, so that you can add your own constraints."""

    cp_model: cp_model.CpModel
    # (supplier, product, warehouse, order week) -> units ordered
    quantity: dict[tuple[int, int, int, int], cp_model.IntVar]
    # (supplier, product, warehouse, order week) -> 1 if this line is ordered
    line_ordered: dict[tuple[int, int, int, int], cp_model.IntVar]
    # (supplier, warehouse, order week) -> 1 if an order goes to this supplier
    order_placed: dict[tuple[int, int, int], cp_model.IntVar]
    # (product, warehouse, week) -> units in stock at the start of the week, after deliveries
    start_stock: dict[tuple[int, int, int], cp_model.LinearExpr]
    # (product, warehouse, week) -> units in stock at the end of the week
    end_stock: dict[tuple[int, int, int], cp_model.IntVar]
    # (product, warehouse, week) -> units of demand that could not be sold
    lost_sales: dict[tuple[int, int, int], cp_model.IntVar]
    # The cost terms of the objective. Add your own terms before you call solve().
    cost_terms: list


def build_model(data: Data) -> Model:
    model = cp_model.CpModel()
    quantity, line_ordered, order_placed = {}, {}, {}
    start_stock, end_stock, lost_sales = {}, {}, {}
    last_week = data.weeks[-1]
    for (supplier_id, product_id), lane in data.lanes.items():
        for warehouse_id in data.warehouses:
            for week in data.weeks:
                # Every order must arrive by the last week.
                if week + lane["lead_time_weeks"] > last_week:
                    continue
                key = (supplier_id, product_id, warehouse_id, week)
                largest_order = data.order_quantity_limit(*key)
                quantity[key] = model.new_int_var(0, largest_order, f"quantity_{key}")
                line_ordered[key] = model.new_bool_var(f"line_ordered_{key}")
                # An order line is either zero or at least the minimum order quantity.
                model.add(quantity[key] >= lane["min_order_quantity"] * line_ordered[key])
                model.add(quantity[key] <= largest_order * line_ordered[key])
                order_key = (supplier_id, warehouse_id, week)
                if order_key not in order_placed:
                    order_placed[order_key] = model.new_bool_var(f"order_placed_{order_key}")
                model.add(line_ordered[key] <= order_placed[order_key])

    for product_id in data.products:
        product_lanes = [lane_key for lane_key in data.lanes if lane_key[1] == product_id]
        for warehouse_id in data.warehouses:
            for week in data.weeks:
                key = (product_id, warehouse_id, week)
                end_stock[key] = model.new_int_var(0, data.capacity_in_week(warehouse_id, week), f"end_stock_{key}")
                lost_sales[key] = model.new_int_var(0, data.demand[key], f"lost_sales_{key}")
                previous_stock = end_stock[product_id, warehouse_id, week - 1] if week > 1 else data.stock[product_id, warehouse_id]
                new_arrivals = sum(
                    quantity[supplier_id, product_id, warehouse_id, week - data.lanes[supplier_id, product_id]["lead_time_weeks"]]
                    for supplier_id, _ in product_lanes
                    if (supplier_id, product_id, warehouse_id, week - data.lanes[supplier_id, product_id]["lead_time_weeks"]) in quantity
                )
                start_stock[key] = previous_stock + data.open_arrivals.get(key, 0) + new_arrivals
                model.add(end_stock[key] == start_stock[key] - data.demand[key] + lost_sales[key])
                # Stock must be sold when there is demand: sales are lost only when the stock is empty.
                stock_is_empty = model.new_bool_var(f"stock_is_empty_{key}")
                model.add(lost_sales[key] <= data.demand[key] * stock_is_empty)
                model.add(end_stock[key] == 0).only_enforce_if(stock_is_empty)

    for warehouse_id in data.warehouses:
        for week in data.weeks:
            model.add(sum(end_stock[product_id, warehouse_id, week] for product_id in data.products)
                      <= data.capacity_in_week(warehouse_id, week))

    cost_terms = (
        [round(data.price_in_week(supplier, product, week) * MONEY_SCALE) * variable
         for (supplier, product, _, week), variable in quantity.items()]
        + [round(data.suppliers[key[0]]["order_cost"] * MONEY_SCALE) * variable for key, variable in order_placed.items()]
        + [round(data.products[key[0]]["storage_cost"] * MONEY_SCALE) * variable for key, variable in end_stock.items()]
        + [round(data.products[key[0]]["shortage_cost"] * MONEY_SCALE) * variable for key, variable in lost_sales.items()]
        + [
            -round(REMAINING_STOCK_VALUE * data.lowest_price[product_id] * MONEY_SCALE) * end_stock[product_id, warehouse_id, last_week]
            for product_id in data.products for warehouse_id in data.warehouses
        ]
    )
    return Model(model, quantity, line_ordered, order_placed, start_stock, end_stock, lost_sales, cost_terms)


def solve(model: Model, deterministic_time: float = 60.0, *, wall_time_limit: float | None = None) -> dict | None:
    """Return a plan if CP-SAT found a solution."""
    result = solve_with_status(model, deterministic_time, wall_time_limit=wall_time_limit)
    return result if "orders" in result else None


def solve_with_status(model: Model, deterministic_time: float = 60.0, *, wall_time_limit: float | None = None,
                      solution_callback: cp_model.CpSolverSolutionCallback | None = None) -> dict:
    """Optimize with fixed search settings and retain the status even without a solution."""
    model.cp_model.minimize(sum(model.cost_terms))
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 8
    solver.parameters.random_seed = 1
    solver.parameters.interleave_search = True
    solver.parameters.max_deterministic_time = deterministic_time
    if wall_time_limit is not None:
        solver.parameters.max_time_in_seconds = wall_time_limit
    status = solver.solve(model.cp_model, solution_callback)
    result = {"status": solver.status_name(status), "seconds": round(solver.wall_time, 1)}
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return result
    orders = [
        {"SupplierId": key[0], "ProductId": key[1], "WarehouseId": key[2], "OrderWeek": key[3], "Quantity": solver.value(variable)}
        for key, variable in sorted(model.quantity.items())
        if solver.value(variable) > 0
    ]
    return {
        **result,
        "cost": solver.objective_value / MONEY_SCALE,
        "lower_bound": solver.best_objective_bound / MONEY_SCALE,
        "orders": orders,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Calculate the basic purchase plan.")
    parser.add_argument("--db", default="data/db.sqlite", help="path of the database")
    parser.add_argument("--out", default="plan.json", help="where to write the plan")
    parser.add_argument("--time", type=float, default=60.0, help="solver limit in deterministic time")
    arguments = parser.parse_args()

    data = load_data(arguments.db)
    for lane in data.skipped_lanes:
        supplier_name = data.suppliers[lane["SupplierId"]]["name"]
        product_name = data.products[lane["ProductId"]]["name"]
        print(f"Warning: {supplier_name} cannot deliver {product_name} in this plan: {lane['reason']}.")
    plan = solve(build_model(data), arguments.time)
    if plan is None:
        raise SystemExit("No plan is possible.")
    with open(arguments.out, "w") as handle:
        json.dump({"orders": plan["orders"]}, handle, indent=1)
    print(f"{plan['status']}: cost {plan['cost']:,.0f} euros, lower bound {plan['lower_bound']:,.0f}, "
          f"{len(plan['orders'])} order lines, {plan['seconds']} seconds. Plan written to {arguments.out}.")


if __name__ == "__main__":
    main()
