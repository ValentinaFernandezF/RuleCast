"""Persisted resolver results: compatibility, invalidation, and migration safety."""

from contextlib import closing
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import shutil
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from resolver_helpers import DB, catalog, fixture, her_draft  # noqa: E402
from rulecast.resolver import Catalog, resolve  # noqa: E402
from rulecast.resolver.models import Resolution  # noqa: E402
from rulecast.resolver.serialization import dump_resolved_rule, load_resolved_rule  # noqa: E402
from rulecast.store import RuleStore  # noqa: E402


class ResolvedStorageTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name) / "db.sqlite"
        shutil.copyfile(DB, self.db)
        self.store = RuleStore(str(self.db))

    def save(self, draft=None):
        resolution = resolve(draft or her_draft("ex-01 safety stock"), Catalog.load(str(self.db)))
        self.assertFalse(resolution.problems)
        self.store.add_pending(resolution)
        self.store.approve()
        return resolution.adds[0]

    def test_round_trip_survives_reopen_without_resolving_again(self):
        expected = self.save()
        self.assertEqual(RuleStore(str(self.db)).list_active()[0].resolved_rule, expected)

    def test_resolution_is_saved_while_pending_but_not_activated(self):
        resolution = resolve(her_draft("ex-02 closure"), catalog())
        self.store.add_pending(resolution)
        with closing(sqlite3.connect(self.db)) as connection, connection:
            status, encoded = connection.execute("SELECT status, resolved_rule FROM rulecast_rule").fetchone()
        self.assertEqual(status, "pending")
        self.assertEqual(load_resolved_rule(encoded), resolution.adds[0])
        self.assertEqual(self.store.list_active(), [])

    def test_fingerprint_ignores_rule_store_writes_and_dictionary_order(self):
        before = catalog().fingerprint()
        self.save()
        self.assertEqual(Catalog.load(str(self.db)).fingerprint(), before)
        reordered = replace(catalog(), products=dict(reversed(list(catalog().products.items()))))
        self.assertEqual(reordered.fingerprint(), before)

    def test_changed_demand_invalidates_saved_resolution(self):
        stored = self.save()
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("UPDATE Forecast SET Quantity = Quantity + 100 WHERE ProductId = 7")
        changed = Catalog.load(str(self.db))
        self.assertFalse(stored.is_current(changed.fingerprint()))
        refreshed = resolve(her_draft("ex-01 safety stock"), changed).adds[0]
        self.assertNotEqual(refreshed.checks, stored.checks)

    def test_changed_resolver_version_is_not_current(self):
        stored = self.save()
        self.assertFalse(replace(stored, resolver_version=stored.resolver_version + 1)
                         .is_current(catalog().fingerprint()))

    def test_invalid_addition_does_not_discard_previous_pending_proposal(self):
        valid = resolve(her_draft("ex-02 closure"), catalog())
        self.store.add_pending(valid)
        invalid = replace(valid.adds[0], checks=({"type": "sum", "value": float("nan")},))
        with self.assertRaises(ValueError):
            self.store.add_pending(Resolution(adds=(invalid,)))
        self.store.approve()
        self.assertEqual(self.store.list_active()[0].resolved_rule, valid.adds[0])

    def test_unknown_storage_version_and_corrupt_payload_are_rejected(self):
        rule = resolve(her_draft("ex-02 closure"), catalog()).adds[0]
        payload = json.loads(dump_resolved_rule(rule))
        bad_version = deepcopy(payload)
        bad_version["storage_version"] = 999
        with self.assertRaises(ValueError):
            load_resolved_rule(json.dumps(bad_version))
        del payload["rule"]["scope_ids"]
        with self.assertRaises(ValueError):
            load_resolved_rule(json.dumps(payload))

    def test_mismatch_between_saved_draft_and_resolution_is_rejected(self):
        self.save()
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("UPDATE rulecast_rule SET draft_rule = '{}' WHERE status = 'active'")
        with self.assertRaisesRegex(ValueError, "inconsistent"):
            self.store.list_active()

    def test_loaded_objects_do_not_mutate_saved_data(self):
        expected = self.save()
        loaded = self.store.list_active()[0].resolved_rule
        loaded.scope_ids["products"].clear()
        self.assertEqual(self.store.list_active()[0].resolved_rule, expected)

    def test_replace_remove_and_reset_preserve_storage_behavior(self):
        self.save(fixture("ex-07-t1.json"))
        replacement = resolve(her_draft("ex-07 replace"), catalog(), self.store.list_active())
        self.store.add_pending(replacement)
        self.store.approve()
        self.assertEqual(self.store.list_active()[0].resolved_rule, replacement.adds[0])
        removal = resolve(her_draft("ex-07 remove"), catalog(), self.store.list_active())
        self.store.add_pending(removal)
        self.store.approve()
        self.assertEqual(self.store.list_active(), [])
        self.store.reset()
        self.save()
        self.assertEqual(self.store.list_active()[0].rule_id, "R1")
        self.assertIsNotNone(self.store.list_active()[0].resolved_rule)


class LegacyMigrationTests(unittest.TestCase):
    def test_additive_migration_preserves_active_pending_and_business_rows(self):
        with TemporaryDirectory() as directory:
            db = Path(directory) / "db.sqlite"
            shutil.copyfile(DB, db)
            draft = her_draft("ex-02 closure")["operations"][0]["rules"][0]
            pending_draft = her_draft("ex-01 safety stock")["operations"][0]["rules"][0]
            with closing(sqlite3.connect(db)) as connection, connection:
                original_products = connection.execute("SELECT * FROM Product ORDER BY Id").fetchall()
                connection.execute("CREATE TABLE rulecast_change_set (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                                   "status TEXT NOT NULL, planner_text TEXT NOT NULL, files TEXT NOT NULL, "
                                   "removes TEXT NOT NULL)")
                connection.execute("CREATE TABLE rulecast_rule (row INTEGER PRIMARY KEY AUTOINCREMENT, "
                                   "rule_id TEXT UNIQUE, change_set INTEGER NOT NULL, status TEXT NOT NULL, "
                                   "planner_text TEXT NOT NULL, files TEXT NOT NULL, draft_rule TEXT NOT NULL, "
                                   "summary TEXT NOT NULL, replaces TEXT NOT NULL, replaced_by TEXT)")
                connection.execute("INSERT INTO rulecast_change_set VALUES (1, 'approved', '', '[]', '[]')")
                connection.execute("INSERT INTO rulecast_change_set VALUES (2, 'pending', '', '[]', '[]')")
                for rule_id, change_set, status, rule in (
                    ("R1", 1, "active", draft), (None, 2, "pending", pending_draft)
                ):
                    connection.execute("INSERT INTO rulecast_rule "
                                       "(rule_id, change_set, status, planner_text, files, draft_rule, summary, replaces) "
                                       "VALUES (?, ?, ?, '', '[]', ?, 'Legacy rule', '[]')",
                                       (rule_id, change_set, status, json.dumps(rule)))
            store = RuleStore(str(db))
            legacy = store.list_active()[0]
            self.assertEqual(legacy.rule_id, "R1")
            self.assertEqual(legacy.draft_rule, draft)
            self.assertIsNone(legacy.resolved_rule)
            self.assertEqual(store.approve().added, ("R2",))
            self.assertEqual(len(RuleStore(str(db)).list_active()), 2)
            with closing(sqlite3.connect(db)) as connection, connection:
                self.assertEqual(connection.execute("SELECT * FROM Product ORDER BY Id").fetchall(), original_products)
                self.assertEqual([row[1] for row in connection.execute("PRAGMA table_info(rulecast_rule)")]
                                 .count("resolved_rule"), 1)


if __name__ == "__main__":
    unittest.main()
