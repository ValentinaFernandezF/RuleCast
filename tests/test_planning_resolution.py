"""Saved resolution reuse and guarded persistence."""

from contextlib import closing
from dataclasses import replace
from pathlib import Path
import shutil
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from resolver_helpers import DB, catalog, fixture, her_draft
from rulecast.resolver import Catalog, resolve
from rulecast.planning import calculate_candidate, prepare_resolved_rules, select_rule_set
from rulecast.store import RuleStore


class ResolutionReuseTests(unittest.TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.db = Path(self.folder.name) / "db.sqlite"
        shutil.copyfile(DB, self.db)
        self.store = RuleStore(str(self.db))
        resolution = resolve(her_draft("ex-01 safety stock"), catalog())
        self.store.add_pending(resolution)
        self.store.approve()

    def prepare(self):
        snapshot = self.store.resolution_snapshot()
        return snapshot, calculate_candidate(snapshot, snapshot["active_rules"])

    def change_demand(self):
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("UPDATE Forecast SET Quantity = Quantity + 100 WHERE ProductId = 7")

    def test_current_rules_do_not_call_resolver_and_hash_once(self):
        snapshot = self.store.resolution_snapshot()
        data = Catalog.from_snapshot(snapshot["catalog"])
        with patch("rulecast.planning.engine.resolve_rule", side_effect=AssertionError("Unexpected resolution")), \
             patch.object(Catalog, "fingerprint", autospec=True, wraps=None, return_value=data.fingerprint()) as digest:
            result = prepare_resolved_rules(select_rule_set(snapshot["active_rules"]), data)
        self.assertTrue(result.ok)
        self.assertEqual(result.refreshes, {})
        digest.assert_called_once()

    def test_changed_demand_refreshes_and_persists_without_activation(self):
        before = self.store.list_active()[0]
        self.change_demand()
        snapshot, result = self.prepare()
        self.assertEqual(result.stage, "rules_resolved")
        self.assertEqual(result.problems, ())
        self.assertNotEqual(result.rules[0].resolved_rule.checks, before.resolved_rule.checks)
        self.assertEqual(self.store.list_active()[0], before)
        self.store.refresh_resolutions(result.refreshes, expected_token=snapshot["state_token"])
        stored = self.store.list_active()[0]
        self.assertEqual(stored.resolved_rule, result.rules[0].resolved_rule)
        self.assertEqual((stored.rule_id, stored.status, stored.draft_rule),
                         (before.rule_id, before.status, before.draft_rule))
        self.assertEqual(self.prepare()[1].refreshes, {})

    def test_legacy_resolution_is_generated_once(self):
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("UPDATE rulecast_rule SET resolved_rule = NULL")
        snapshot, result = self.prepare()
        self.assertIn("R1", result.refreshes)
        self.store.refresh_resolutions(result.refreshes, expected_token=snapshot["state_token"])
        self.assertEqual(self.prepare()[1].refreshes, {})

    def test_resolver_version_change_requires_refresh(self):
        snapshot = self.store.resolution_snapshot()
        active = snapshot["active_rules"][0]
        stale = replace(active, resolved_rule=replace(active.resolved_rule, resolver_version=999))
        result = prepare_resolved_rules(select_rule_set([stale]), Catalog.from_snapshot(snapshot["catalog"]))
        self.assertTrue(result.ok)
        self.assertIn("R1", result.refreshes)

    def test_snapshot_is_detached_from_later_database_changes(self):
        snapshot = self.store.resolution_snapshot()
        old = Catalog.from_snapshot(snapshot["catalog"])
        self.change_demand()
        self.assertEqual(Catalog.from_snapshot(snapshot["catalog"]), old)
        self.assertNotEqual(Catalog.load(str(self.db)).fingerprint(), old.fingerprint())

    def test_refresh_rejects_later_business_data_changes(self):
        self.change_demand()
        snapshot, result = self.prepare()
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("UPDATE Stock SET Quantity = Quantity + 1 WHERE ProductId = 1")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.store.refresh_resolutions(result.refreshes, expected_token=snapshot["state_token"])

    def test_reset_rejects_old_refresh_even_after_identical_rules_are_recreated(self):
        snapshot, result = self.prepare()
        self.store.reset()
        self.store.add_pending(resolve(her_draft("ex-01 safety stock"), catalog()))
        self.store.approve()
        with self.assertRaisesRegex(ValueError, "changed"):
            self.store.refresh_resolutions({"R1": result.rules[0].resolved_rule},
                                           expected_token=snapshot["state_token"])

    def test_scope_change_returns_question_and_no_partial_results(self):
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("UPDATE Product SET Category = 'Snacks' WHERE Id = 7")
        snapshot, result = self.prepare()
        self.assertEqual(result.rules, ())
        self.assertEqual(result.refreshes, {})
        self.assertEqual(result.problems[0].code, "scope_changed")

    def test_unresolvable_legacy_rule_returns_problems(self):
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("UPDATE rulecast_rule SET resolved_rule = NULL")
            connection.execute("UPDATE Product SET Category = 'Snacks' WHERE Category = 'Drinks'")
        _, result = self.prepare()
        self.assertTrue(result.problems)
        self.assertEqual(result.rules, ())
        self.assertEqual(result.refreshes, {})

    def test_refresh_batch_rolls_back_if_one_rule_is_invalid(self):
        self.change_demand()
        snapshot, result = self.prepare()
        before = self.store.list_active()
        bad = replace(result.rules[0].resolved_rule, draft_rule={"draft_key": "wrong"})
        with self.assertRaises(ValueError):
            self.store.refresh_resolutions({"R1": result.rules[0].resolved_rule, "R999": bad},
                                           expected_token=snapshot["state_token"])
        self.assertEqual(self.store.list_active(), before)

    def test_read_only_snapshot_preserves_database_and_catalog_semantics(self):
        before = self.db.read_bytes()
        snapshot = self.store.resolution_snapshot()
        self.assertEqual(Catalog.from_snapshot(snapshot["catalog"]), catalog())
        self.assertEqual(self.db.read_bytes(), before)

    def test_proposed_resolution_is_prepared_but_never_refreshed_as_active(self):
        snapshot = self.store.resolution_snapshot()
        proposed = resolve(her_draft("ex-02 closure"), catalog())
        result = calculate_candidate(snapshot, snapshot["active_rules"], proposed)
        self.assertEqual(len(result.rules), 2)
        self.assertEqual(result.refreshes, {})
        self.assertEqual(len(self.store.list_active()), 1)

    def test_rules_from_a_different_snapshot_are_rejected(self):
        snapshot = self.store.resolution_snapshot()
        with self.assertRaisesRegex(ValueError, "captured"):
            calculate_candidate(snapshot, [])


if __name__ == "__main__":
    unittest.main()
