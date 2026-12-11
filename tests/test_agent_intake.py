"""Phase 1 contract checks without model or solver dependencies."""

import base64
import copy
import json
from pathlib import Path
import unittest

from rulecast.agent import Attachment, InputIssue, PreparedMessage, prepare_message


KIT = Path(__file__).resolve().parents[1] / "challenge"


class FakeModel:
    """Test consumer recording the prepared input for later phases."""

    def __init__(self):
        self.received = None

    def interpret(self, message):
        self.received = message
        return {"operation": "add", "supplier_name": "Wiszelka"}


class MessageIntakeTests(unittest.TestCase):
    def test_official_wiszelka_message_reaches_fake_consumer_unchanged(self):
        case = json.loads((KIT / "examples/cases/ex-02.json").read_text(encoding="utf-8"))
        payload = {"text": case["turns"][0]["say"], "files": []}
        prepared = prepare_message(payload)
        self.assertIsInstance(prepared, PreparedMessage)
        model = FakeModel()
        draft = model.interpret(prepared)
        self.assertEqual(model.received.text, payload["text"])
        self.assertEqual(model.received.files, ())
        self.assertEqual(draft["supplier_name"], "Wiszelka")

    def test_all_official_document_formats_are_preserved(self):
        for path in sorted((KIT / "examples/documents").iterdir()):
            with self.subTest(file=path.name):
                encoded = base64.b64encode(path.read_bytes()).decode("ascii")
                payload = {
                    "text": "Please apply the rule from this document.",
                    "files": [{"name": path.name, "content_base64": encoded}],
                }
                prepared = prepare_message(payload)
                self.assertIsInstance(prepared, PreparedMessage)
                self.assertEqual(prepared.text, payload["text"])
                self.assertEqual(prepared.files, (Attachment(path.name, encoded),))

    def test_attachment_only_message_and_multiple_files(self):
        files = [
            {"name": "first.txt", "content_base64": "QQ=="},
            {"name": "second.csv", "content_base64": "Qg=="},
        ]
        prepared = prepare_message({"files": files})
        self.assertIsInstance(prepared, PreparedMessage)
        self.assertEqual(prepared.text, "")
        self.assertEqual([file.name for file in prepared.files], ["first.txt", "second.csv"])

    def test_short_answer_keeps_separate_context_snapshot(self):
        context = {
            "active_rule_summaries": [{"id": "R1", "summary": "Existing stock rule"}],
            "pending_clarification": {
                "question": "Which country is Mekoralis Trading in?",
                "draft": {"supplier_name": "Mekoralis Trading"},
            },
            "confirmed_facts": [],
        }
        original = copy.deepcopy(context)
        payload = {"text": "It is in Vietnam."}
        prepared = prepare_message(payload, context=context)
        self.assertIsInstance(prepared, PreparedMessage)
        self.assertEqual(prepared.context, original)
        self.assertEqual(context, original)
        context["pending_clarification"]["draft"]["supplier_name"] = "Changed by caller"
        self.assertEqual(
            prepared.context["pending_clarification"]["draft"]["supplier_name"],
            "Mekoralis Trading",
        )
        prepared.context["active_rule_summaries"].clear()
        self.assertEqual(context["active_rule_summaries"], original["active_rule_summaries"])

    def test_empty_message_has_actionable_issue(self):
        for payload in ({}, {"text": ""}, {"text": " \n\t", "files": []}):
            with self.subTest(payload=payload):
                result = prepare_message(payload)
                self.assertIsInstance(result, InputIssue)
                self.assertEqual(result.code, "empty_message")
                self.assertEqual(result.field, "$")

    def test_malformed_envelopes_name_the_affected_field(self):
        cases = [
            ([], "$"),
            (None, "$"),
            ({"text": None}, "text"),
            ({"text": 42}, "text"),
            ({"text": "Rule", "files": None}, "files"),
            ({"text": "Rule", "files": {}}, "files"),
            ({"text": "Rule", "files": ["policy.pdf"]}, "files[0]"),
            ({"text": "Rule", "files": [{}]}, "files[0].name"),
            ({"files": [{"name": " ", "content_base64": "QQ=="}]}, "files[0].name"),
            ({"files": [{"name": 5, "content_base64": "QQ=="}]}, "files[0].name"),
            ({"files": [{"name": "policy.pdf"}]}, "files[0].content_base64"),
            ({"files": [{"name": "policy.pdf", "content_base64": " "}]}, "files[0].content_base64"),
            ({"files": [{"name": "policy.pdf", "content_base64": 12}]}, "files[0].content_base64"),
        ]
        for payload, field in cases:
            with self.subTest(payload=payload):
                result = prepare_message(payload)
                self.assertIsInstance(result, InputIssue)
                self.assertEqual(result.field, field)
                self.assertTrue(result.message)

    def test_invalid_context_is_an_input_issue(self):
        result = prepare_message({"text": "A reply"}, context=[])
        self.assertIsInstance(result, InputIssue)
        self.assertEqual(result.code, "invalid_context")

    def test_original_whitespace_is_preserved(self):
        text = "  Rule with evidence\n  and another line.  "
        self.assertEqual(prepare_message({"text": text}).text, text)

    def test_context_is_explicit_and_never_leaks_between_calls(self):
        first = prepare_message({"text": "First"}, context={"answer": "Vietnam"})
        second = prepare_message({"text": "Second", "context": {"answer": "untrusted"}})
        self.assertEqual(first.context, {"answer": "Vietnam"})
        self.assertEqual(second.context, {})
        second.context["new"] = "value"
        self.assertEqual(prepare_message({"text": "Third"}).context, {})

    def test_structural_validation_preserves_bytes_for_the_file_reader(self):
        # Phase 2 owns base64 decoding and supported-type checks.
        payload = {"files": [{"name": "policy.unknown", "content_base64": "not-base64"}]}
        prepared = prepare_message(payload)
        self.assertIsInstance(prepared, PreparedMessage)
        self.assertEqual(prepared.files[0].content_base64, "not-base64")


if __name__ == "__main__":
    unittest.main()
