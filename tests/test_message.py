"""Reply step and handle_message, with a fake model client (no network)."""

import base64
from contextlib import closing
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx2
from openai import OpenAI

sys.path.insert(0, str(Path(__file__).resolve().parent))
from resolver_helpers import DB, KIT, catalog, fixture, her_draft  # noqa: E402
sys.path.insert(0, str(KIT / "tests"))
from run_tests import contains_words  # noqa: E402
from rulecast.planning import RuleSelectionError  # noqa: E402
from rulecast.message import handle_message, proposal_text, reply_for, reply_type  # noqa: E402
from rulecast.resolver import Problem, Resolution, check_resolution, resolve  # noqa: E402
from rulecast.resolver.models import REPLY_TYPES, Removal  # noqa: E402
from rulecast.store import ConversationStore, RuleStore  # noqa: E402


def first_rule(draft: dict) -> dict:
    return draft["operations"][0]["rules"][0]


def misspelled() -> dict:
    draft = fixture("ex-03.json")
    first_rule(draft)["scope"]["products"]["values"] = ["Olive Oil 500ml"]
    return draft


def problem(code: str, **extra) -> Problem:
    fields = dict(message="Something blocks this rule.", entity={"type": "product", "name": "Olive Oil 500 ml"},
                  value=14, candidates=("R1: Castorella weeks 2-4",), affected=("Coconut Milk 400 ml",))
    fields.update(extra)
    return Problem(code, REPLY_TYPES[code], **fields)


class ReplyTest(unittest.TestCase):
    def test_every_problem_code_names_its_cause(self):
        for code in REPLY_TYPES:
            with self.subTest(code=code):
                reply = reply_for(Resolution(problems=(problem(code),)), catalog())
                self.assertEqual(reply["type"], REPLY_TYPES[code])
                for words in ("Olive Oil 500 ml", "14", "R1: Castorella weeks 2-4", "Coconut Milk 400 ml"):
                    self.assertTrue(contains_words(reply["text"], [[words]]), (words, reply["text"]))

    def test_real_problems_name_their_cause(self):
        resolution = resolve(misspelled(), catalog())
        text = reply_for(resolution, catalog())["text"]
        self.assertTrue(contains_words(text, [["Olive Oil 500ml"], ["Olive Oil 500 ml"]]), text)
        draft = her_draft("ex-01 safety stock")
        first_rule(draft)["scope"]["products"] = {"kind": "all"}
        first_rule(draft)["bound"]["amount"]["value"] = 90
        resolution = check_resolution(resolve(draft, catalog()), catalog())
        reply = reply_for(resolution, catalog())
        self.assertEqual(reply["type"], "decline")
        for p in resolution.problems:
            words = [[p.entity["name"]], [f"{p.value['needed']:,}"], [f"{p.value['capacity']:,}"]]
            self.assertTrue(contains_words(reply["text"], words), reply["text"])

    def test_priority_decline_then_data_gap_then_question(self):
        q, gap, no = problem("name_not_found"), problem("data_missing"), problem("unsupported_rule")
        for problems, kind in [((q,), "question"), ((q, gap), "data_gap"), ((gap, q, no), "decline"),
                               ((q, no), "decline")]:
            resolution = Resolution(problems=problems)
            self.assertEqual(reply_type(resolution), kind)
            lines = reply_for(resolution, catalog())["text"].splitlines()
            self.assertEqual(len(lines), 1 + len(problems), "every problem is listed")

    def test_proposal_text(self):
        resolution = resolve(her_draft("ex-01 safety stock"), catalog())
        text = proposal_text(resolution, catalog())
        (rule,) = resolution.adds
        self.assertIn(rule.summary, text)
        self.assertIn("Safety stock applies from the first week a new order can arrive", text)
        self.assertNotIn("Products matched", text)
        self.assertTrue(text.endswith("Approve to activate."))

    def test_keyword_selection_lists_the_products(self):
        draft = her_draft("ex-02 closure")
        first_rule(draft)["scope"]["products"] = {"kind": "match", "field": "name_contains", "values": ["coconut"]}
        first_rule(draft)["scope"]["suppliers"]["values"] = ["Lotavana Foods"]
        resolution = resolve(draft, catalog())
        text = proposal_text(resolution, catalog())
        names = [catalog().products[p]["name"] for p in resolution.adds[0].scope_ids["products"]]
        self.assertTrue(names)
        for name in names:
            self.assertIn(name, text)

    def test_replace_and_remove_name_the_old_rule(self):
        text = proposal_text(Resolution(removes=(Removal("R1", "description", "Old closure."),)), catalog())
        self.assertIn("This removes R1: Old closure.", text)
        adds = resolve(her_draft("ex-02 closure"), catalog()).adds
        text = proposal_text(Resolution(adds, (Removal("R1", "description", "Old closure."),)), catalog())
        self.assertIn("This replaces R1: Old closure.", text)


class FakeModel:
    """A real OpenAI client on a local transport: returns the queued drafts, or an error status."""

    def __init__(self, test, *answers):
        self.answers, self.payloads = list(answers), []
        self.client = OpenAI(api_key="test-key", max_retries=0,
                             http_client=httpx2.Client(transport=httpx2.MockTransport(self.handle)))
        test.addCleanup(self.client.close)

    def handle(self, request):
        self.payloads.append(json.loads(json.loads(request.content)["input"][1]["content"]))
        answer = self.answers.pop(0)
        if isinstance(answer, int):
            return httpx2.Response(answer, json={"error": {"message": "fake", "type": "server_error"}})
        return httpx2.Response(200, json={
            "id": "resp_test", "object": "response", "created_at": 1, "model": "test-model", "status": "completed",
            "output": [{"id": "msg_test", "type": "message", "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "text": json.dumps(answer), "annotations": []}]}],
            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2,
                      "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0}},
        })


class HandleMessageTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.db = Path(self.folder.name) / "db.sqlite"
        shutil.copyfile(DB, self.db)
        self.store, self.conversation = RuleStore(str(self.db)), ConversationStore(str(self.db))

    def send(self, model: FakeModel, text: str, files=()):
        body = {"text": text, "files": [{"name": Path(f).name, "content_base64": base64.b64encode(
            Path(f).read_bytes()).decode()} for f in files]}
        return handle_message(body, database_path=self.db, catalog=catalog(), model="test-model",
                              client=model.client)

    def pending_rules(self) -> int:
        with closing(sqlite3.connect(self.db)) as connection:
            return connection.execute("SELECT COUNT(*) FROM rulecast_rule WHERE status = 'pending'").fetchone()[0]

    def context(self) -> dict:
        return self.conversation.load().context

    def test_proposal_is_pending_not_active(self):
        result = self.send(FakeModel(self, her_draft("ex-02 closure")), "Do not order from Wiszelka in weeks 4-6.")
        self.assertEqual(result.reply["type"], "proposal")
        self.assertEqual((self.pending_rules(), self.store.list_active()), (1, []))
        self.assertEqual(result.candidate.rules[0].resolved_rule, result.resolution.adds[0])
        context = self.context()
        self.assertEqual([m["role"] for m in context["messages"]], ["planner", "agent"])
        self.assertIsNone(context["pending_request"])

    def test_question_keeps_the_request_pending(self):
        text = "We always want at least 500 units of Olive Oil 500ml."
        notes = KIT / "examples" / "documents" / "operations_meeting_notes.txt"
        result = self.send(FakeModel(self, misspelled()), text, [notes])
        self.assertEqual(result.reply["type"], "question")
        self.assertEqual(self.pending_rules(), 0)
        context = self.context()
        self.assertEqual((context["pending_request"], context["pending_draft"]), (text, misspelled()))
        clarification = context["pending_clarification"]
        self.assertEqual(clarification["reply_type"], "question")
        self.assertEqual([(p["code"], p["entity"]["name"]) for p in clarification["problems"]],
                         [("name_not_found", "Olive Oil 500ml")])
        self.assertTrue(context["evidence"])
        self.assertTrue(all(e["source_id"].startswith("attachment:1/") for e in context["evidence"]))

    def test_answer_sees_the_pending_fields_then_decline_clears_them(self):
        soft = her_draft("ex-01 safety stock")
        first_rule(soft)["strength"] = {"mode": "soft", "penalty_euros_per_measure_unit": 2}  # still unsupported
        model = FakeModel(self, misspelled(), soft)
        self.send(model, "We always want at least 500 units of Olive Oil 500ml.")
        result = self.send(model, "Yes, Olive Oil 500 ml.")
        conversation = model.payloads[1]["conversation"]
        self.assertEqual(conversation["pending_request"], "We always want at least 500 units of Olive Oil 500ml.")
        self.assertEqual(conversation["pending_clarification"]["problems"][0]["code"], "name_not_found")
        self.assertIn("context:pending_request", model.payloads[1]["sources"])
        self.assertEqual(result.reply["type"], "decline")
        context = self.context()
        self.assertEqual((context["pending_request"], context["pending_draft"], context["pending_clarification"]),
                         (None, None, None))
        self.assertEqual(len(context["messages"]), 4)

    def test_model_error_asks_to_send_again(self):
        result = self.send(FakeModel(self, 500, 500), "Keep 30 days of safety stock for all drinks.")
        self.assertEqual(result.reply["type"], "question")
        self.assertIn("send it again", result.reply["text"])
        context = self.context()
        self.assertEqual(context["pending_request"], "Keep 30 days of safety stock for all drinks.")
        self.assertEqual(context["pending_clarification"]["problems"][0]["code"], "service_error")
        self.assertEqual(self.pending_rules(), 0)

    def approve(self, name: str):
        self.store.add_pending(resolve(her_draft(name), catalog()))
        self.store.approve()

    def assert_asks_again(self, result, code: str):
        self.assertEqual(result.reply["type"], "question")
        self.assertIn("send it again", result.reply["text"])
        self.assertEqual(self.context()["pending_clarification"]["problems"][0]["code"], code)
        self.assertEqual(self.pending_rules(), 0)

    def test_broken_rule_store_asks_to_send_again(self):
        self.approve("ex-01 safety stock")
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("UPDATE rulecast_rule SET summary = 'edited' WHERE status = 'active'")
        result = self.send(FakeModel(self, her_draft("ex-02 closure")), "Do not order from Wiszelka in weeks 4-6.")
        self.assert_asks_again(result, "rule_store_error")

    def test_rule_selection_error_asks_to_send_again(self):
        with patch("rulecast.planning.engine.select_rule_set", side_effect=RuleSelectionError("invalid_rule", "bad rule")):
            result = self.send(FakeModel(self, her_draft("ex-02 closure")), "Do not order from Wiszelka in weeks 4-6.")
        self.assert_asks_again(result, "invalid_rule")

    def test_active_rule_that_no_longer_resolves_blocks_the_proposal(self):
        self.approve("ex-01 safety stock")
        broken = her_draft("ex-01 safety stock")["operations"][0]["rules"][0]
        broken["scope"]["products"] = {"kind": "match", "field": "name", "values": ["No Such Product 1 l"]}
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("UPDATE rulecast_rule SET draft_rule = ?, resolved_rule = NULL WHERE status = 'active'",
                               (json.dumps(broken),))
        result = self.send(FakeModel(self, her_draft("ex-02 closure")), "Do not order from Wiszelka in weeks 4-6.")
        self.assertNotEqual(result.reply["type"], "proposal")
        self.assertIn("No Such Product 1 l", result.reply["text"])
        self.assertIn("Active rule R1", result.reply["text"])
        self.assertEqual(self.pending_rules(), 0)

    def test_capacity_override_is_used_when_checking_a_new_stock_floor(self):
        draft = her_draft("ex-15 capacity overlay")
        change = draft["operations"][0]["rules"][0]
        change["change"] = {"field": "warehouse_capacity", "operation": "set", "value": 0}
        self.store.add_pending(resolve(draft, catalog()))
        self.store.approve()

        model = FakeModel(self, her_draft("ex-01 safety stock"))
        result = self.send(model, "Keep safety stock for all drinks.")
        self.assertEqual(result.reply["type"], "decline")
        self.assertTrue(any(p.code == "impossible_rule" and p.value["capacity"] == 0
                            for p in result.resolution.problems))
        self.assertIsNone(result.candidate)
        self.assertEqual(self.pending_rules(), 0)

    def test_capacity_decrease_conflicts_with_an_active_stock_floor(self):
        self.approve("ex-01 safety stock")
        draft = her_draft("ex-15 capacity overlay")
        draft["operations"][0]["rules"][0]["change"] = {
            "field": "warehouse_capacity", "operation": "set", "value": 0}
        result = self.send(FakeModel(self, draft), "Set warehouse capacity to zero.")
        self.assertEqual(result.reply["type"], "question")
        self.assertTrue(any(p.code == "rule_conflict" and p.affected == ("R1",)
                            for p in result.resolution.problems))
        self.assertEqual(self.pending_rules(), 0)

    def test_stated_facts_are_used_and_remembered(self):
        country = lambda supplier, value: {  # noqa: E731
            "field": "supplier.country", "entities": [{"entity_type": "supplier", "name": supplier}],
            "value": value, "scope": "current_case", "source_refs": ["planner_message"]}
        names = [catalog().suppliers[i.key[0]]["name"] for i in catalog().issues
                 if (i.table, i.field) == ("Supplier", "Country")]
        self.assertGreater(len(names), 1)
        rule = her_draft("ex-11 country correction and clarified draft; original instruction remains in context")
        first = self.send(FakeModel(self, dict(rule, data_facts=[country(names[0], "Vietnam")])),
                          f"{names[0]} is in Vietnam. Use 45 days for products from Thailand.").reply
        self.assertEqual(first["type"], "data_gap")
        self.assertNotIn(names[0], first["text"])
        self.assertTrue(all(name in first["text"] for name in names[1:]))
        answer = {"schema_version": "1.0", "operations": [], "unresolved": [],
                  "data_facts": [country(name, "Thailand") for name in names[1:]]}
        second = self.send(FakeModel(self, answer), "They are in Thailand.")
        self.assertEqual(second.reply["type"], "proposal")
        self.assertEqual(len(self.context()["confirmed_facts"]), len(names))
        self.assertEqual(self.pending_rules(), 2)
        by_days = {r.draft_rule["bound"]["amount"]["value"]: set(r.scope_ids["products"])
                   for r in second.resolution.adds}
        self.assertEqual(set(by_days), {20, 45})
        self.assertFalse(by_days[20] & by_days[45])
        self.assertEqual(by_days[20] | by_days[45], set(catalog().products))

    def test_a_newer_fact_replaces_the_older_one(self):
        from rulecast.message import merge_facts
        fact = lambda value: {"field": "supplier.country", "value": value, "scope": "current_case",  # noqa: E731
                              "entities": [{"entity_type": "supplier", "name": "Mekoralis Trading"}],
                              "source_refs": ["planner_message"]}
        self.assertEqual(merge_facts([fact("Laos")], [fact("Vietnam")], catalog()), [fact("Vietnam")])

    def test_invalid_body_is_declined_without_a_turn(self):
        result = handle_message({"text": 5}, database_path=self.db, catalog=catalog())
        self.assertEqual(result.reply["type"], "decline")
        self.assertEqual(self.context()["messages"], [])

    def test_ex07_three_turns(self):
        model = FakeModel(self, fixture("ex-07-t1.json"), her_draft("ex-07 replace"), her_draft("ex-07 remove"))
        turns = [("Do not order from Castorella Alimentos in weeks 2 to 4.", ["R1"]),
                 ("Change of plan: the Castorella closure is in weeks 6 to 8. Replace the old rule.", ["R2"]),
                 ("Castorella found a solution. Remove the closure rule completely.", [])]
        for text, active in turns:
            before = [r.rule_id for r in self.store.list_active()]
            result = self.send(model, text)
            self.assertEqual(result.reply["type"], "proposal", result.reply["text"])
            self.assertEqual([r.rule_id for r in self.store.list_active()], before, "nothing changes before approval")
            self.store.approve()
            self.assertEqual([r.rule_id for r in self.store.list_active()], active)
        self.assertIn("This removes R2", result.reply["text"])


if __name__ == "__main__":
    unittest.main()
