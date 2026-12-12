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
    def load(cls, database_path: str) -> "Catalog":
        data = planner.load_data(str(database_path))
        connection = sqlite3.connect(f"file:{database_path}?mode=ro", uri=True)
        try:
            extra = {row[0]: (row[1], row[2]) for row in connection.execute(
                "SELECT Id, SKU, ShelfLifeDays FROM Product")}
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
