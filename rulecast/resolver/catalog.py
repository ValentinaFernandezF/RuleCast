"""Read-only planning data for the resolver, loaded through the kit's planner."""

from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import sys

_PLANNER_DIR = Path(__file__).resolve().parents[2] / "challenge" / "planner"
if str(_PLANNER_DIR) not in sys.path:
    sys.path.insert(0, str(_PLANNER_DIR))
import planner  # noqa: E402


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
