"""Negative cases: each draft gives the expected problem, with the cause named in the message."""

from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from resolver_helpers import catalog, fixture, her_draft, jsonschema, schema_errors  # noqa: E402
from rulecast.resolver import resolve  # noqa: E402


def first_rule(draft: dict) -> dict:
    return draft["operations"][0]["rules"][0]


def active(rule_id: str, draft: dict, summary: str):
    return SimpleNamespace(rule_id=rule_id, draft_rule=first_rule(draft), summary=summary)


def closure(weeks: tuple[int, int]) -> dict:
    draft = fixture("ex-07-t1.json")
    first_rule(draft)["time"]["selection"].update(from_week=weeks[0], to_week=weeks[1])
    return draft


class ProblemsTest(unittest.TestCase):
    def problems(self, draft: dict, active_rules=(), evidence_ids=None, expected_count=1):
        if jsonschema is not None:
            self.assertEqual(schema_errors(draft), [], "test draft must follow the schema")
        resolution = resolve(draft, catalog(), active_rules, evidence_ids)
        self.assertFalse(resolution.ok)
        self.assertEqual(len(resolution.problems), expected_count, resolution.problems)
        return resolution.problems

    def test_misspelled_product_name(self):
        draft = fixture("ex-03.json")
        first_rule(draft)["scope"]["products"]["values"] = ["Olive Oil 500ml"]
        (problem,) = self.problems(draft)
        self.assertEqual((problem.code, problem.reply_type), ("name_not_found", "question"))
        self.assertIn("Olive Oil 500 ml", problem.candidates)
        self.assertEqual(problem.entity, {"type": "product", "name": "Olive Oil 500ml"})
        self.assertIn("Olive Oil 500ml", problem.message)

    def test_unknown_category(self):
        draft = her_draft("ex-01 safety stock")
        first_rule(draft)["scope"]["products"]["values"] = ["Drink"]
        (problem,) = self.problems(draft)
        self.assertEqual((problem.code, problem.entity["type"]), ("name_not_found", "category"))
        self.assertIn("Drinks", problem.candidates)

    def test_names_match_case_insensitive_after_trimming(self):
        draft = her_draft("ex-01 safety stock")
        first_rule(draft)["scope"]["products"]["values"] = ["  drinks "]
        self.assertTrue(resolve(draft, catalog()).ok)

    def test_week_outside_horizon(self):
        draft = closure((12, 14))
        (problem,) = self.problems(draft)
        self.assertEqual((problem.code, problem.value), ("week_out_of_range", 14))
        self.assertIn("14", problem.message)

    def test_stock_floor_only_before_first_arrival(self):
        draft = her_draft("ex-01 safety stock")
        first_rule(draft)["time"]["selection"] = {"kind": "week_range", "from_week": 1, "to_week": 2}
        (problem,) = self.problems(draft)
        self.assertEqual((problem.code, problem.reply_type), ("no_effect_in_weeks", "question"))
        self.assertIn("Oat Drink 1 l", problem.message)

    def test_remove_with_two_matching_rules_is_ambiguous(self):
        rules = [active("R1", closure((2, 4)), "Castorella weeks 2-4"),
                 active("R2", closure((9, 10)), "Castorella weeks 9-10")]
        (problem,) = self.problems(her_draft("ex-07 remove"), rules)
        self.assertEqual(problem.code, "target_ambiguous")
        self.assertEqual(problem.candidates, ("R1: Castorella weeks 2-4", "R2: Castorella weeks 9-10"))

    def test_remove_when_nothing_is_active(self):
        (problem,) = self.problems(her_draft("ex-07 remove"))
        self.assertEqual(problem.code, "target_not_found")
        self.assertIn("Castorella Alimentos", problem.message)

    def test_remove_by_description_ignores_rules_of_other_suppliers(self):
        rules = [active("R1", closure((2, 4)), "Castorella"), active("R2", her_draft("ex-02 closure"), "Wiszelka")]
        resolution = resolve(her_draft("ex-07 remove"), catalog(), rules)
        self.assertEqual([r.rule_id for r in resolution.removes], ["R1"])

    def test_target_by_rule_id(self):
        draft = her_draft("ex-07 remove")
        draft["operations"][0]["targets"][0]["rule_id"] = "R1"
        rules = [active("R1", closure((2, 4)), "Castorella")]
        self.assertEqual([(r.rule_id, r.matched_by) for r in resolve(draft, catalog(), rules).removes],
                         [("R1", "rule_id")])
        draft["operations"][0]["targets"][0]["rule_id"] = "R7"
        (problem,) = self.problems(draft, rules)
        self.assertEqual((problem.code, problem.value), ("target_not_found", "R7"))

    def test_description_without_catalog_names(self):
        draft = her_draft("ex-07 remove")
        draft["operations"][0]["targets"][0]["description"] = "the old rule"
        (problem,) = self.problems(draft, [active("R1", closure((2, 4)), "Castorella")])
        self.assertEqual(problem.code, "target_not_found")

    def test_end_stock_maximum_is_unsupported(self):
        draft = her_draft("ex-01 safety stock")
        first_rule(draft)["bound"]["operator"] = "<="
        (problem,) = self.problems(draft)
        self.assertEqual((problem.code, problem.reply_type), ("unsupported_rule", "decline"))

    def test_model_unresolved_blocks(self):
        (problem,) = self.problems(her_draft("ex-11 initial country scope ambiguity"))
        self.assertEqual((problem.code, problem.reply_type), ("model_unresolved", "question"))
        self.assertIn("Thailand", problem.message)
        draft = her_draft("ex-01 safety stock")
        draft["unresolved"] = [{"kind": "unsupported_concept", "field": "measure", "entities": [],
                                "description": "Stock value is not supported.", "question": None,
                                "source_refs": ["planner_message"]}]
        (problem,) = self.problems(draft)
        self.assertEqual((problem.code, problem.reply_type), ("model_unresolved", "decline"))

    def test_data_facts_and_data_changes_are_unsupported(self):
        draft = her_draft("ex-01 safety stock")
        draft["data_facts"] = [{"entities": [{"entity_type": "supplier", "name": "Mekoralis Trading"}],
                                "field": "supplier.country", "value": "Vietnam", "scope": "current_case",
                                "source_refs": ["planner_message"]}]
        (problem,) = self.problems(draft)
        self.assertEqual((problem.code, problem.reply_type), ("unsupported_rule", "decline"))
        (problem,) = self.problems(her_draft("ex-15 capacity overlay"))
        self.assertEqual((problem.code, problem.reply_type), ("unsupported_rule", "decline"))

    def test_empty_draft_and_duplicate_keys(self):
        (problem,) = self.problems({"schema_version": "1.0", "operations": [], "data_facts": [], "unresolved": []})
        self.assertEqual(problem.code, "invalid_draft")
        draft = fixture("ex-05-t1.json")
        draft["operations"][0]["rules"][1]["draft_key"] = "snacks_hamburg"
        (problem,) = self.problems(draft)
        self.assertEqual((problem.code, problem.value), ("invalid_draft", "snacks_hamburg"))

    def test_unknown_evidence_reference(self):
        (problem,) = self.problems(her_draft("ex-02 closure"), evidence_ids={"attachment:1/line:1"})
        self.assertEqual((problem.code, problem.value), ("invalid_draft", "planner_message"))
        self.assertTrue(resolve(her_draft("ex-02 closure"), catalog(), evidence_ids={"planner_message"}).ok)

    def test_supplier_without_selected_product(self):
        draft = her_draft("ex-02 closure")
        first_rule(draft)["scope"]["products"] = {"kind": "match", "field": "name", "values": ["Olive Oil 500 ml"]}
        (problem,) = self.problems(draft)
        self.assertEqual(problem.code, "empty_scope")


if __name__ == "__main__":
    unittest.main()
