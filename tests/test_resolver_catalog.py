"""Catalog checks against direct queries on the kit database."""

from pathlib import Path
import sqlite3
import unittest

from rulecast.resolver import Catalog


KIT = Path(__file__).resolve().parents[1] / "challenge"
DB = KIT / "data" / "db.sqlite"


class CatalogTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = Catalog.load(str(DB))
        cls.db = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)

    @classmethod
    def tearDownClass(cls):
        cls.db.close()

    def count(self, sql):
        return self.db.execute(sql).fetchone()[0]

    def test_counts_match_tables(self):
        self.assertEqual(len(self.catalog.products), self.count("SELECT COUNT(*) FROM Product"))
        self.assertEqual(len(self.catalog.suppliers), self.count("SELECT COUNT(*) FROM Supplier"))
        self.assertEqual(len(self.catalog.warehouses), self.count("SELECT COUNT(*) FROM Warehouse"))
        self.assertEqual(self.catalog.weeks, tuple(range(1, self.count("SELECT PlanningWeeks FROM Settings") + 1)))

    def test_lanes_split_by_lead_time(self):
        with_lead = self.count("SELECT COUNT(*) FROM Supplier_Product WHERE LeadTimeWeeks IS NOT NULL")
        self.assertEqual(len(self.catalog.lanes), with_lead)
        skipped = self.db.execute(
            "SELECT SupplierId, ProductId FROM Supplier_Product WHERE LeadTimeWeeks IS NULL ORDER BY 1, 2").fetchall()
        self.assertEqual(self.catalog.skipped_lanes, tuple(skipped))
        self.assertIn((5, 21), self.catalog.skipped_lanes)
        self.assertNotIn((5, 21), self.catalog.lanes)

    def test_demand_13_is_retailer_forecast_sum(self):
        rows = self.db.execute(
            "SELECT f.ProductId, r.WarehouseId, SUM(f.Quantity) FROM Forecast f "
            "JOIN Retailer r ON r.Id = f.RetailerId WHERE f.Week BETWEEN 1 AND 13 GROUP BY 1, 2").fetchall()
        self.assertEqual(len(rows), len(self.catalog.demand_13))
        for product, warehouse, total in rows:
            self.assertEqual(self.catalog.demand_13[product, warehouse], total)

    def test_first_arrival_is_one_plus_shortest_lead_time(self):
        rows = self.db.execute(
            "SELECT ProductId, 1 + MIN(LeadTimeWeeks) FROM Supplier_Product "
            "WHERE LeadTimeWeeks IS NOT NULL GROUP BY ProductId").fetchall()
        self.assertEqual(dict(rows), self.catalog.first_arrival)

    def test_product_attributes_include_sku(self):
        sku, category = self.db.execute("SELECT SKU, Category FROM Product WHERE Id = 17").fetchone()
        self.assertEqual(self.catalog.products[17]["sku"], sku)
        self.assertEqual(self.catalog.products[17]["category"], category)


if __name__ == "__main__":
    unittest.main()
