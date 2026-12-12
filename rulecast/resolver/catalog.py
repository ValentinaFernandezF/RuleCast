"""Read-only planning data for the resolver, loaded through the kit's planner."""

from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import statistics
import sys

_PLANNER_DIR = Path(__file__).resolve().parents[2] / "challenge" / "planner"
if str(_PLANNER_DIR) not in sys.path:
    sys.path.insert(0, str(_PLANNER_DIR))
import planner  # noqa: E402

PRICE_OUTLIER_FACTOR = 10
_KEYS = {"Product": ("Id",), "Supplier": ("Id",), "Supplier_Product": ("SupplierId", "ProductId"),
         "Warehouse": ("Id",)}
_POSITIVE = {"Supplier_Product": ("Price", "LeadTimeWeeks", "MinOrderQuantity"), "Warehouse": ("Capacity",),
             "Product": ("ShelfLifeDays",)}
_CODED_TEXT = {"Supplier": ("Country",)}
MISSING, IMPLAUSIBLE = "missing", "implausible"


@dataclass(frozen=True)
class DataIssue:
    table: str
    key: tuple[int, ...]
    field: str
    value: object
    kind: str
    reason: str


def _rows(connection, table: str) -> list[dict]:
    cursor = connection.execute(f"SELECT * FROM {table}")
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, row)) for row in cursor]


def find_issues(connection) -> tuple[DataIssue, ...]:
    """Missing and implausible values, by generic rules per kind of field (docs/RESOLVER.md, Checks)."""
    issues, tables = [], {table: _rows(connection, table) for table in _KEYS}
    for table, rows in tables.items():
        key = _KEYS[table]
        for row in rows:
            ids = tuple(row[k] for k in key)
            for field, value in row.items():
                if value is None:
                    issues.append(DataIssue(table, ids, field, None, MISSING, f"{field} is missing"))
                elif field in _POSITIVE.get(table, ()) and value <= 0:
                    issues.append(DataIssue(table, ids, field, value, IMPLAUSIBLE, f"{field} is not positive"))
        for field in _CODED_TEXT.get(table, ()):
            values = [row[field] for row in rows if row[field] is not None]
            names = [v for v in values if len(v) > 3]
            if len(names) * 2 > len(values):
                issues += [DataIssue(table, tuple(row[k] for k in key), field, row[field], IMPLAUSIBLE,
                                     f"{field} '{row[field]}' looks like a code, the other values are full names")
                           for row in rows if row[field] is not None and len(row[field]) <= 3]
    issues += _price_outliers(tables["Supplier_Product"], {r["Id"]: r["Category"] for r in tables["Product"]})
    return tuple(issues)


def _price_outliers(lanes: list[dict], category: dict[int, str]) -> list[DataIssue]:
    priced = [lane for lane in lanes if lane["Price"] is not None and lane["Price"] > 0]
    issues = []
    for lane in priced:
        others = [o["Price"] for o in priced if o["ProductId"] == lane["ProductId"] and o is not lane]
        if others:
            reference, against = min(others), "the lowest other price of the product"
        else:
            reference = statistics.median(o["Price"] for o in priced
                                          if category[o["ProductId"]] == category[lane["ProductId"]])
            against = "the median price of its category"
        if lane["Price"] >= PRICE_OUTLIER_FACTOR * reference:
            issues.append(DataIssue("Supplier_Product", (lane["SupplierId"], lane["ProductId"]), "Price",
                                    lane["Price"], IMPLAUSIBLE,
                                    f"Price {lane['Price']} is {lane['Price'] / reference:.0f} times {against} "
                                    f"({reference})"))
    return issues


@dataclass(frozen=True)
class Catalog:
    weeks: tuple[int, ...]
    products: dict[int, dict]
    suppliers: dict[int, dict]
    warehouses: dict[int, dict]
    lanes: dict[tuple[int, int], dict]
    skipped_lanes: tuple[tuple[int, int], ...]
    demand_13: dict[tuple[int, int], int]
    first_arrival: dict[int, int | None]
    issues: tuple[DataIssue, ...] = ()

    def issues_of(self, table: str, field: str) -> dict[tuple[int, ...], DataIssue]:
        return {issue.key: issue for issue in self.issues if issue.table == table and issue.field == field}

    @property
    def last_week(self) -> int:
        return self.weeks[-1]

    def fingerprint(self) -> str:
        """Identify the inputs consumed by the current resolver, not a solved plan.

        Tuple-keyed mappings become sorted rows so the digest is independent of
        dictionary insertion order. Rule-store writes do not affect this digest.
        Extend these inputs/version when new resolution semantics need more data.
        """
        payload = {
            "weeks": self.weeks,
            "products": sorted(self.products.items()),
            "suppliers": sorted(self.suppliers.items()),
            "warehouses": sorted(self.warehouses.items()),
            "lanes": [(s, p, lane) for (s, p), lane in sorted(self.lanes.items())],
            "skipped_lanes": sorted(self.skipped_lanes),
            "demand_13": [(p, w, units) for (p, w), units in sorted(self.demand_13.items())],
            "first_arrival": sorted(self.first_arrival.items()),
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return sha256(encoded.encode("utf-8")).hexdigest()

    @classmethod
    def capture(cls, connection) -> dict:
        names = ("Settings", "Product", "Supplier", "Warehouse", "Supplier_Product", "Forecast", "Retailer",
                 "Stock", "Purchase_Order")
        return {name: [dict(row) for row in connection.execute(f"SELECT * FROM {name}")]
                for name in names}

    @classmethod
    def from_snapshot(cls, snapshot: dict) -> "Catalog":
        from copy import deepcopy
        rows = deepcopy(snapshot)
        weeks = tuple(range(1, rows["Settings"][0]["PlanningWeeks"] + 1))
        products = {r["Id"]: {"name": r["Name"], "category": r["Category"],
                              "sku": r["SKU"], "shelf_life_days": r["ShelfLifeDays"]}
                    for r in rows["Product"]}
        suppliers = {r["Id"]: {"name": r["Name"], "country": r["Country"]} for r in rows["Supplier"]}
        warehouses = {r["Id"]: {"name": r["Name"], "capacity": r["Capacity"]} for r in rows["Warehouse"]}
        lanes = {(r["SupplierId"], r["ProductId"]): {"price": r["Price"],
                  "lead_time_weeks": r["LeadTimeWeeks"], "min_order_quantity": r["MinOrderQuantity"]}
                 for r in rows["Supplier_Product"] if r["LeadTimeWeeks"] is not None}
        skipped = tuple(sorted((r["SupplierId"], r["ProductId"]) for r in rows["Supplier_Product"]
                               if r["LeadTimeWeeks"] is None))
        demand = {(p, w): 0 for p in products for w in warehouses}
        retailers = {r["Id"]: r["WarehouseId"] for r in rows["Retailer"]}
        for row in rows["Forecast"]:
            if row["Week"] in weeks:
                demand[row["ProductId"], retailers[row["RetailerId"]]] += row["Quantity"]
        first = {}
        for product in products:
            leads = [lane["lead_time_weeks"] for (_, p), lane in lanes.items() if p == product]
            first[product] = 1 + min(leads) if leads else None
        return cls(weeks, products, suppliers, warehouses, lanes, skipped, demand, first)

    @classmethod
    def load(cls, database_path: str) -> "Catalog":
        connection = sqlite3.connect(f"file:{database_path}?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("BEGIN")
            return cls.from_snapshot(cls.capture(connection))
        finally:
            connection.close()
        products = {
            pid: {"name": row["name"], "category": row["category"],
                  "sku": extra[pid][0], "shelf_life_days": extra[pid][1]}
            for pid, row in data.products.items()
        }
        suppliers = {sid: {"name": row["name"], "country": row["country"]} for sid, row in data.suppliers.items()}
        warehouses = {wid: {"name": row["name"], "capacity": row["capacity"]} for wid, row in data.warehouses.items()}
        demand_13 = {
            (pid, wid): sum(data.demand.get((pid, wid, week), 0) for week in data.weeks)
            for pid in products for wid in warehouses
        }
        first_arrival = {}
        for pid in products:
            leads = [lane["lead_time_weeks"] for (_, lane_pid), lane in data.lanes.items() if lane_pid == pid]
            first_arrival[pid] = 1 + min(leads) if leads else None
        return cls(
            weeks=tuple(data.weeks), products=products, suppliers=suppliers, warehouses=warehouses,
            lanes=dict(data.lanes),
            skipped_lanes=tuple(sorted((lane["SupplierId"], lane["ProductId"]) for lane in data.skipped_lanes)),
            demand_13=demand_13, first_arrival=first_arrival,
        )
