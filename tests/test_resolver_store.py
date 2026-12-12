"""Rule store and multi-turn operations against the case files (on a copy of the database)."""

from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from resolver_helpers import DB, assert_checks_equal, case_turn, catalog, fixture, her_draft  # noqa: E402
from rulecast.resolver import resolve  # noqa: E402
from rulecast.store import RuleStore  # noqa: E402
from rulecast.store.rules import DuplicateRuleError  # noqa: E402

KIT_TABLES = ("Product", "Supplier", "Supplier_Product", "Warehouse", "Retailer", "Stock", "Purchase_Order",
              "Forecast", "Settings")


def kit_dump(path) -> list:
    with closing(sqlite3.connect(path)) as connection:
        return [(table, connection.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()) for table in KIT_TABLES]


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.db = Path(self.folder.name) / "db.sqlite"
        shutil.copyfile(DB, self.db)
        self.store = RuleStore(str(self.db))

    def tearDown(self):
        self.folder.cleanup()

    def run_turn(self, draft: dict, text: str = ""):
        resolution = resolve(draft, catalog(), self.store.list_active())
        self.assertEqual(resolution.problems, ())
        self.store.add_pending(resolution, text)
        return self.store.approve()

    def assert_active_match_case(self, case_id: str, turn: int):
        active = self.store.list_active()
        want = case_turn(case_id, turn)["after_approval"]["rules"]
        self.assertEqual(len(active), len(want), f"{case_id} T{turn}: number of active rules")
        for stored, case_rule in zip(active, want):
            self.assertIsNotNone(stored.resolved_rule)
            self.assertTrue(stored.resolved_rule.is_current(catalog().fingerprint()))
            assert_checks_equal(self, stored.resolved_rule.checks, case_rule["checks"],
                                f"{case_id} T{turn} {stored.rule_id}")


class MultiTurnCasesTest(StoreTestCase):
    def test_ex05_later_rule_is_added_next_to_earlier_ones(self):
        self.assertEqual(self.run_turn(fixture("ex-05-t1.json")).added, ("R1", "R2"))
        self.assert_active_match_case("ex-05", 1)
        self.assertEqual(self.run_turn(fixture("ex-05-t2.json")).added, ("R3",))
        self.assert_active_match_case("ex-05", 2)

    def test_ex07_replace_then_remove(self):
        self.run_turn(fixture("ex-07-t1.json"))
        self.assert_active_match_case("ex-07", 1)
        change = self.run_turn(her_draft("ex-07 replace"))
        self.assertEqual((change.added, change.removed), (("R2",), ("R1",)))
        self.assert_active_match_case("ex-07", 2)
        self.assertEqual(self.store.list_active()[0].replaces, ("R1",))
        change = self.run_turn(her_draft("ex-07 remove"))
        self.assertEqual((change.added, change.removed), ((), ("R2",)))
        self.assert_active_match_case("ex-07", 3)


class RuleStoreTest(StoreTestCase):
    def test_cannot_activate_two_identical_rules_in_one_proposal(self):
        draft = her_draft("ex-02 closure")
        requested = draft["operations"][0]["rules"]
        requested.append({**requested[0], "draft_key": "second_copy"})
        resolution = resolve(draft, catalog())
        self.assertTrue(resolution.ok, resolution.problems)
        pending = self.store.add_pending(resolution)
        with self.assertRaisesRegex(DuplicateRuleError, "same rule twice"):
            self.store.approve()
        self.assertEqual(self.store.pending_id(), pending)
        self.assertEqual(self.store.list_active(), [])

    def test_pending_is_not_active_until_approved(self):
        self.store.add_pending(resolve(her_draft("ex-01 safety stock"), catalog()), "drinks")
        self.assertEqual(self.store.list_active(), [])
        self.store.approve()
        self.assertEqual([r.rule_id for r in self.store.list_active()], ["R1"])

    def test_new_message_discards_the_previous_pending_change(self):
        self.store.add_pending(resolve(her_draft("ex-01 safety stock"), catalog()))
        self.store.add_pending(resolve(her_draft("ex-02 closure"), catalog()))
        self.assertEqual(self.store.approve().added, ("R1",))
        self.assertEqual(self.store.list_active()[0].draft_rule["draft_key"], "closure")

    def test_approve_without_pending_returns_none(self):
        self.assertIsNone(self.store.approve())

    def test_reset_empties_store_and_restarts_ids(self):
        self.run_turn(fixture("ex-05-t1.json"))
        self.store.reset()
        self.assertEqual(self.store.list_active(), [])
        self.assertEqual(self.run_turn(her_draft("ex-02 closure")).added, ("R1",))

    def test_stored_rule_preserves_both_draft_and_complete_resolution(self):
        draft = her_draft("ex-01 safety stock")
        expected = resolve(draft, catalog()).adds[0]
        self.run_turn(draft, "Keep 30 days of safety stock for all drinks.")
        stored = self.store.list_active()[0]
        self.assertEqual(stored.draft_rule, draft["operations"][0]["rules"][0])
        self.assertEqual(stored.planner_text, "Keep 30 days of safety stock for all drinks.")
        self.assertEqual(stored.resolved_rule, expected)
        with closing(sqlite3.connect(self.db)) as connection:
            columns = {row[1] for row in connection.execute("PRAGMA table_info(rulecast_rule)")}
        self.assertFalse({"items", "checks", "units"} & columns)
        self.assertIn("resolved_rule", columns)

    def test_resolution_with_problems_cannot_become_pending(self):
        draft = her_draft("ex-02 closure")
        draft["operations"][0]["rules"][0]["scope"]["suppliers"]["values"] = ["Nobody GmbH"]
        with self.assertRaises(ValueError):
            self.store.add_pending(resolve(draft, catalog()))

    def test_kit_tables_are_never_written(self):
        before = kit_dump(self.db)
        self.run_turn(fixture("ex-07-t1.json"))
        self.run_turn(her_draft("ex-07 replace"))
        self.store.reset()
        self.assertEqual(kit_dump(self.db), before)
        with closing(sqlite3.connect(self.db)) as connection:
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertEqual({t for t in tables if t not in KIT_TABLES and t != "sqlite_sequence"},
                         {"rulecast_rule", "rulecast_change_set", "rulecast_store_state"})


if __name__ == "__main__":
    unittest.main()
