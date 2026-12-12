"""Persistence, case isolation and stale-write checks on disposable SQLite files."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from rulecast.agent import PreparedMessage, prepare_message
from rulecast.store import ConversationStore, RuleStore, StaleConversationState


class ConversationStoreTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = str(Path(self.directory.name) / "db.sqlite")
        self.store = ConversationStore(self.path)

    def test_new_case_has_empty_context_and_survives_reopening(self):
        snapshot = self.store.load()
        self.assertEqual(snapshot.revision, 0)
        self.assertEqual(snapshot.context["messages"], [])
        self.assertIsNone(snapshot.context["pending_clarification"])
        self.assertEqual(ConversationStore(self.path).load(), snapshot)

    def test_pending_question_and_evidence_survive_restart_and_feed_message_intake(self):
        snapshot = self.store.load()
        snapshot.context["messages"] = [
            {"role": "planner", "text": "Keep 45 days for products from Thailand."},
            {"role": "agent", "text": "Which country is Mekoralis Trading in?"},
        ]
        snapshot.context["pending_request"] = snapshot.context["messages"][0]["text"]
        snapshot.context["pending_draft"] = {"supplier_country": "Thailand"}
        snapshot.context["pending_clarification"] = {
            "question": "Which country is Mekoralis Trading in?",
        }
        snapshot.context["evidence"] = [{
            "source_id": "attachment:1/page:1",
            "text": "Original policy excerpt",
            "name": "policy.pdf",
        }]
        saved = self.store.save(snapshot.context, expected_revision=snapshot.revision)
        loaded = ConversationStore(self.path).load()
        self.assertEqual(loaded, saved)
        prepared = prepare_message({"text": "Mekoralis is in Vietnam."}, context=loaded.context)
        self.assertIsInstance(prepared, PreparedMessage)
        self.assertEqual(
            prepared.context["pending_clarification"]["question"],
            "Which country is Mekoralis Trading in?",
        )
        self.assertEqual(prepared.context["evidence"], snapshot.context["evidence"])

    def test_snapshots_and_inputs_are_detached_from_persisted_state(self):
        snapshot = self.store.load()
        snapshot.context["confirmed_facts"].append({"country": "Vietnam"})
        self.assertEqual(self.store.load().context["confirmed_facts"], [])
        saved = self.store.save(snapshot.context, expected_revision=snapshot.revision)
        saved.context["confirmed_facts"].clear()
        snapshot.context["confirmed_facts"].clear()
        self.assertEqual(self.store.load().context["confirmed_facts"], [{"country": "Vietnam"}])

    def test_stale_save_and_repeated_save_preserve_newer_context(self):
        snapshot = self.store.load()
        saved = self.store.save({"messages": [{"text": "first"}]}, expected_revision=snapshot.revision)
        with self.assertRaises(StaleConversationState):
            self.store.save({"messages": [{"text": "stale"}]}, expected_revision=snapshot.revision)
        self.assertEqual(self.store.load(), saved)

    def test_reset_clears_all_context_and_rejects_an_old_inflight_turn(self):
        snapshot = self.store.load()
        saved = self.store.save(
            {"messages": ["history"], "pending_draft": {"days": 45},
             "confirmed_facts": ["Vietnam"], "evidence": ["document"]},
            expected_revision=snapshot.revision,
        )
        self.store.reset()
        reset = self.store.load()
        self.assertEqual(reset.context, snapshot.context)
        self.assertGreater(reset.revision, saved.revision)
        with self.assertRaises(StaleConversationState):
            self.store.save(saved.context, expected_revision=saved.revision)
        self.store.reset()
        self.assertEqual(self.store.load().context, snapshot.context)

    def test_non_json_or_nonfinite_values_cannot_replace_the_previous_state(self):
        initial = self.store.load()
        for invalid in ({"value": object()}, {"value": float("nan")}, {"value": float("inf")}):
            with self.subTest(invalid=invalid):
                with self.assertRaises((TypeError, ValueError)):
                    self.store.save(invalid, expected_revision=initial.revision)
                self.assertEqual(self.store.load(), initial)

    def test_two_writers_from_same_snapshot_cannot_lose_a_committed_turn(self):
        snapshot = self.store.load()

        def save_turn(number):
            try:
                return self.store.save({"turn": number}, expected_revision=snapshot.revision)
            except StaleConversationState:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(save_turn, [1, 2]))
        winners = [result for result in results if result is not None]
        self.assertEqual(len(winners), 1)
        self.assertEqual(self.store.load(), winners[0])

    def test_coexists_with_rule_store_and_reset_preserves_original_data(self):
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("CREATE TABLE Supplier (Id INTEGER PRIMARY KEY, Name TEXT)")
            connection.execute("INSERT INTO Supplier VALUES (5, 'Wiszelka Partners')")
        rules = RuleStore(self.path)
        snapshot = self.store.load()
        self.store.save({"messages": ["hello"]}, expected_revision=snapshot.revision)
        self.store.reset()
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT * FROM Supplier").fetchall(),
                             [(5, "Wiszelka Partners")])
            tables = {row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )}
        self.assertIn("rulecast_rule", tables)
        self.assertIn("rulecast_change_set", tables)
        rules.reset()
        self.assertEqual(self.store.load().context["messages"], [])


if __name__ == "__main__":
    unittest.main()
