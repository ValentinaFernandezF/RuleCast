"""Step 1: candidate rule selection, input isolation, and approval boundaries."""

from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from importlib import import_module
from pathlib import Path
import shutil
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from resolver_helpers import DB, catalog, fixture, her_draft  # noqa: E402
from rulecast.planning import (  # noqa: E402
    CandidatePreparation, RuleSelectionError, calculate_candidate, select_rule_set,
)
from rulecast.resolver import resolve  # noqa: E402
from rulecast.resolver.models import Problem, Removal, Resolution  # noqa: E402
from rulecast.store import RuleStore, StoredRule  # noqa: E402


def example_rule(name):
    result = resolve(her_draft(name), catalog())
    if result.problems:
        raise AssertionError(result.problems)
    return result.adds[0]


def active_rule(rule_id="R1", rule=None):
    rule = rule if rule is not None else example_rule("ex-01 safety stock")
    return StoredRule(rule_id=rule_id, status="active", planner_text="Approved instruction.",
                      files=(), draft_rule=deepcopy(rule.draft_rule), summary=rule.summary,
                      replaces=(), replaced_by=None, resolved_rule=deepcopy(rule))


def removal(rule_id):
    return Removal(rule_id, "rule_id", "Selected existing rule.")


class RuleSelectionTests(unittest.TestCase):
    def assert_selection_error(self, code, active, change=None):
        with self.assertRaises(RuleSelectionError) as caught:
            select_rule_set(active, change)
        self.assertEqual(caught.exception.code, code)

    def test_empty_baseline_has_no_personalized_rules(self):
        self.assertEqual(select_rule_set([]), ())

    def test_active_rules_keep_ids_drafts_and_saved_resolutions(self):
        active = active_rule()
        selected = select_rule_set([active])
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0].rule_id, "R1")
        self.assertEqual(selected[0].origin, "active")
        self.assertEqual(selected[0].selection_key, "active:R1")
        self.assertEqual(selected[0].draft_rule, active.draft_rule)
        self.assertEqual(selected[0].resolved_rule, active.resolved_rule)

    def test_add_closure_preserves_existing_stock_rule(self):
        stock = active_rule()
        closure = example_rule("ex-02 closure")
        selected = select_rule_set([stock], Resolution(adds=(closure,)))
        self.assertEqual([r.rule_id for r in selected], ["R1", None])
        self.assertEqual([r.resolved_rule.family for r in selected], ["stock_floor", "line_cap"])
        self.assertEqual(selected[1].origin, "proposed")
        self.assertEqual(selected[1].selection_key, f"proposed:{closure.draft_key}")

    def test_proposal_can_add_the_first_rule(self):
        closure = example_rule("ex-02 closure")
        selected = select_rule_set([], Resolution(adds=(closure,)))
        self.assertEqual([r.resolved_rule for r in selected], [closure])
        self.assertIsNone(selected[0].rule_id)

    def test_replacement_only_removes_the_explicit_target(self):
        stock = active_rule()
        old_closure = active_rule("R2", example_rule("ex-02 closure"))
        new_closure = resolve(fixture("ex-07-t1.json"), catalog()).adds[0]
        change = Resolution(adds=(new_closure,), removes=(removal("R2"),))
        selected = select_rule_set([stock, old_closure], change)
        self.assertEqual([r.rule_id for r in selected], ["R1", None])
        self.assertEqual(selected[0].resolved_rule, stock.resolved_rule)
        self.assertEqual(selected[1].resolved_rule, new_closure)

    def test_removal_preserves_unrelated_rules(self):
        active = [active_rule(), active_rule("R2", example_rule("ex-02 closure"))]
        selected = select_rule_set(active, Resolution(removes=(removal("R2"),)))
        self.assertEqual([r.rule_id for r in selected], ["R1"])

    def test_removing_all_rules_is_a_valid_empty_candidate(self):
        selected = select_rule_set([active_rule()], Resolution(removes=(removal("R1"),)))
        self.assertEqual(selected, ())

    def test_combined_additions_and_removals_keep_all_unrelated_rules(self):
        active = [active_rule(), active_rule("R2", example_rule("ex-02 closure")),
                  active_rule("R3", example_rule("ex-06 purchase budget"))]
        additions = resolve(fixture("ex-05-t1.json"), catalog()).adds
        change = Resolution(adds=additions, removes=(removal("R1"), removal("R2")))
        selected = select_rule_set(active, change)
        self.assertEqual([r.rule_id for r in selected], ["R3", None, None])
        self.assertEqual([r.resolved_rule for r in selected[1:]], list(additions))

    def test_draft_keys_can_repeat_across_approved_messages(self):
        rule = example_rule("ex-02 closure")
        selected = select_rule_set([active_rule("R1", rule), active_rule("R2", rule)],
                                   Resolution(adds=(deepcopy(rule),)))
        self.assertEqual([r.selection_key for r in selected],
                         ["active:R1", "active:R2", f"proposed:{rule.draft_key}"])
        self.assertEqual(len(selected), 3)  # Do not silently deduplicate business instructions.

    def test_legacy_and_outdated_resolutions_are_kept_for_step_2(self):
        current = active_rule()
        legacy = replace(current, rule_id="R2", resolved_rule=None)
        outdated = replace(current, rule_id="R3",
                           resolved_rule=replace(current.resolved_rule, catalog_fingerprint="0" * 64))
        selected = select_rule_set([legacy, outdated])
        self.assertIsNone(selected[0].resolved_rule)
        self.assertFalse(selected[1].resolved_rule.is_current(catalog().fingerprint()))
        self.assertEqual(len(selected), 2)

    def test_input_generators_are_supported(self):
        selected = select_rule_set(rule for rule in [active_rule()])
        self.assertEqual([r.rule_id for r in selected], ["R1"])

    def test_duplicate_active_ids_are_rejected(self):
        rule = active_rule()
        self.assert_selection_error("duplicate_active_rule", [rule, deepcopy(rule)])

    def test_non_active_states_are_rejected(self):
        for status in ("pending", "removed", "replaced", "discarded"):
            with self.subTest(status=status):
                self.assert_selection_error("invalid_active_rule", [replace(active_rule(), status=status)])

    def test_invalid_active_objects_and_ids_are_rejected(self):
        self.assert_selection_error("invalid_active_rule", [{}])
        for rule_id in (None, "", "  ", " R1", "R1 "):
            with self.subTest(rule_id=rule_id):
                self.assert_selection_error("invalid_active_rule", [replace(active_rule(), rule_id=rule_id)])

    def test_unknown_removal_is_rejected(self):
        self.assert_selection_error("unknown_removal_target", [active_rule()],
                                    Resolution(removes=(removal("R999"),)))

    def test_repeated_removal_is_rejected(self):
        self.assert_selection_error("duplicate_removal_target", [active_rule()],
                                    Resolution(removes=(removal("R1"), removal("R1"))))

    def test_invalid_removal_objects_are_rejected(self):
        self.assert_selection_error("invalid_removal", [active_rule()], Resolution(removes=("R1",)))

    def test_proposal_with_problems_cannot_partially_apply_valid_additions(self):
        problem = Problem("name_not_found", "question", "Unknown supplier.")
        change = Resolution(adds=(example_rule("ex-02 closure"),),
                            removes=(removal("R1"),), problems=(problem,))
        active = [active_rule()]
        original = deepcopy(active)
        self.assert_selection_error("unresolved_proposal", active, change)
        self.assertEqual(active, original)

    def test_duplicate_keys_within_one_proposal_are_rejected(self):
        rule = example_rule("ex-02 closure")
        self.assert_selection_error("duplicate_draft_key", [], Resolution(adds=(rule, deepcopy(rule))))

    def test_empty_and_unresolved_proposal_types_are_rejected(self):
        self.assert_selection_error("empty_proposal", [], Resolution())
        self.assert_selection_error("invalid_proposal", [], {"operations": []})
        self.assert_selection_error("invalid_addition", [], Resolution(adds=({},)))

    def test_mismatched_draft_and_resolution_are_rejected(self):
        rule = active_rule()
        altered = deepcopy(rule.draft_rule)
        altered["draft_key"] = "changed"
        self.assert_selection_error("inconsistent_rule", [replace(rule, draft_rule=altered)])
        proposed = replace(rule.resolved_rule, draft_key="changed")
        self.assert_selection_error("inconsistent_rule", [], Resolution(adds=(proposed,)))

    def test_mutable_result_does_not_change_the_callers_rules(self):
        active = active_rule()
        expected = deepcopy(active)
        selected = select_rule_set([active])
        selected[0].draft_rule["scope"]["products"]["kind"] = "changed"
        selected[0].resolved_rule.scope_ids["products"].clear()
        self.assertEqual(active, expected)

    def test_later_input_mutation_does_not_change_selected_proposal(self):
        proposal = example_rule("ex-02 closure")
        selected = select_rule_set([], Resolution(adds=(proposal,)))
        expected = deepcopy(selected)
        proposal.scope_ids["suppliers"].clear()
        proposal.checks[0]["items"].clear()
        self.assertEqual(selected, expected)


class CandidatePreparationTests(unittest.TestCase):
    def test_returns_detached_preparation_without_a_plan_or_feasibility_claim(self):
        snapshot = {"revision": 4, "data": {"stock": {"product_1": 100}}}
        active = [active_rule(), active_rule("R2", example_rule("ex-02 closure"))]
        change = Resolution(removes=(removal("R2"),))
        result = calculate_candidate(snapshot, active, change)
        self.assertIsInstance(result, CandidatePreparation)
        self.assertEqual(result.stage, "rules_selected")
        self.assertEqual(result.removed_rule_ids, ("R2",))
        self.assertEqual([r.rule_id for r in result.rules], ["R1"])
        self.assertFalse(hasattr(result, "orders"))
        self.assertFalse(hasattr(result, "feasible"))
        result.snapshot["data"]["stock"]["product_1"] = 0
        self.assertEqual(snapshot["data"]["stock"]["product_1"], 100)
        snapshot["revision"] = 99
        self.assertEqual(result.snapshot["revision"], 4)

    def test_identical_inputs_give_identical_preparations(self):
        active = [active_rule()]
        change = Resolution(adds=(example_rule("ex-02 closure"),))
        first = calculate_candidate({"revision": 1}, active, change)
        second = calculate_candidate({"revision": 1}, active, change)
        self.assertEqual(first, second)

    def test_missing_or_live_resource_snapshot_is_rejected(self):
        with self.assertRaises(RuleSelectionError) as caught:
            calculate_candidate(None, [])
        self.assertEqual(caught.exception.code, "missing_snapshot")
        with closing(sqlite3.connect(":memory:")) as connection:
            with self.assertRaises(RuleSelectionError) as caught:
                calculate_candidate(connection, [])
            self.assertEqual(caught.exception.code, "invalid_snapshot")

    def test_preparation_does_not_resolve_open_database_approve_or_solve(self):
        active = [active_rule()]
        change = Resolution(adds=(example_rule("ex-02 closure"),))
        resolver_module = import_module("rulecast.resolver.resolve")
        with patch("sqlite3.connect", side_effect=AssertionError("Unexpected database read")), \
             patch.object(resolver_module, "resolve_rule", side_effect=AssertionError("Unexpected resolution")), \
             patch("rulecast.resolver.resolve_rule", side_effect=AssertionError("Unexpected resolution")), \
             patch("planner.solve", side_effect=AssertionError("Unexpected solve")), \
             patch.object(RuleStore, "approve", side_effect=AssertionError("Unexpected approval")):
            result = calculate_candidate({"revision": 1}, active, change)
        self.assertEqual(len(result.rules), 2)


class StoredRuleSelectionTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name) / "db.sqlite"
        shutil.copyfile(DB, self.db)
        self.store = RuleStore(str(self.db))

    def approve_draft(self, draft):
        resolution = resolve(draft, catalog(), self.store.list_active())
        self.assertFalse(resolution.problems)
        self.store.add_pending(resolution)
        self.store.approve()

    def test_ex05_add_stronger_future_rule_keeps_earlier_rules_and_database_unchanged(self):
        self.approve_draft(fixture("ex-05-t1.json"))
        active = self.store.list_active()
        change = resolve(fixture("ex-05-t2.json"), catalog(), active)
        self.assertFalse(change.problems)
        before = sha256(self.db.read_bytes()).hexdigest()
        result = calculate_candidate({"revision": 3}, active, change)
        self.assertEqual([r.rule_id for r in result.rules], ["R1", "R2", None])
        self.assertEqual(self.store.list_active(), active)
        self.assertEqual(sha256(self.db.read_bytes()).hexdigest(), before)

    def test_ex07_replacement_and_removal_do_not_activate_before_approval(self):
        self.approve_draft(fixture("ex-07-t1.json"))
        active = self.store.list_active()
        replacement = resolve(her_draft("ex-07 replace"), catalog(), active)
        self.assertFalse(replacement.problems)
        selected = select_rule_set(active, replacement)
        self.assertEqual(len(selected), 1)
        self.assertIsNone(selected[0].rule_id)
        self.assertEqual(selected[0].resolved_rule.weeks, (6, 7, 8))
        self.assertEqual(self.store.list_active(), active)

        self.approve_draft(her_draft("ex-07 replace"))
        active = self.store.list_active()
        removal_change = resolve(her_draft("ex-07 remove"), catalog(), active)
        self.assertFalse(removal_change.problems)
        self.assertEqual(select_rule_set(active, removal_change), ())
        self.assertEqual(self.store.list_active(), active)

    def test_removal_from_before_reset_cannot_target_a_missing_rule(self):
        self.approve_draft(fixture("ex-07-t1.json"))
        change = resolve(her_draft("ex-07 remove"), catalog(), self.store.list_active())
        self.store.reset()
        with self.assertRaises(RuleSelectionError) as caught:
            select_rule_set(self.store.list_active(), change)
        self.assertEqual(caught.exception.code, "unknown_removal_target")


if __name__ == "__main__":
    unittest.main()
