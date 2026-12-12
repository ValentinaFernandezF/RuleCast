"""Use the real SDK with a local transport; all model responses are simulated."""

from copy import deepcopy
from dataclasses import replace
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import httpx2
from openai import OpenAI

from rulecast.agent import build_briefing, interpret, prepare_message, read_attachments


ROOT = Path(__file__).resolve().parents[1]


class InterpreterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.briefing = build_briefing(read_attachments(prepare_message({
            "text": "Do not order from Wiszelka in weeks 4 through 6.", "files": [],
        })), database_path=ROOT / "challenge/data/db.sqlite")
        cls.examples = json.loads(
            (ROOT / "contracts/examples/openai_rule_drafts.json").read_text(encoding="utf-8")
        )
        cls.closure = cls.examples[0]["draft"]

    def client(self, handler):
        client = OpenAI(
            api_key="test-key",
            http_client=httpx2.Client(transport=httpx2.MockTransport(handler)),
            max_retries=0,
        )
        self.addCleanup(client.close)
        return client

    def response_body(self, text):
        return {
            "id": "resp_test", "object": "response", "created_at": 1,
            "model": "test-model", "status": "completed",
            "output": [{
                "id": "msg_test", "type": "message", "role": "assistant", "status": "completed",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            }],
            "usage": {
                "input_tokens": 100, "output_tokens": 20, "total_tokens": 120,
                "input_tokens_details": {"cached_tokens": 0},
                "output_tokens_details": {"reasoning_tokens": 0},
            },
        }

    def simulate(self, body):
        client = self.client(lambda request: httpx2.Response(200, json=body))
        return interpret(self.briefing, client=client, model="test-model", max_retries=0)

    def test_completed_draft_uses_exact_briefing_and_schema(self):
        requests = []

        def handler(request):
            requests.append(json.loads(request.content))
            self.assertEqual(request.url.path, "/v1/responses")
            return httpx2.Response(200, json=self.response_body(json.dumps(self.closure)))

        response = interpret(self.briefing, client=self.client(handler), model="test-model")
        self.assertTrue(response.ok)
        self.assertEqual(response.draft, self.closure)
        self.assertEqual(requests[0]["text"]["format"]["schema"], self.briefing.schema)
        self.assertEqual(requests[0]["input"], self.briefing.to_request("test-model")["input"])
        self.assertEqual(requests[0]["max_output_tokens"], 8192)
        self.assertEqual(response.usage["total_tokens"], 120)
        self.assertEqual(response.response_id, "resp_test")
        self.assertEqual(response.conversation_revision, self.briefing.conversation_revision)
        self.assertGreaterEqual(response.elapsed_seconds, 0)

    def test_all_contract_examples_pass_the_response_parser(self):
        for example in self.examples:
            with self.subTest(example=example["example"]):
                result = self.simulate(self.response_body(json.dumps(example["draft"])))
                self.assertTrue(result.ok, result.issue)
                self.assertEqual(result.draft, example["draft"])

    def test_malformed_json_duplicate_properties_and_nonfinite_numbers_are_rejected(self):
        for text in ("", "not JSON", '{"a": 1, "a": 2}', '{"x": NaN}',
                     '{"x": Infinity}', '{"x": 1e999}', "{truncated"):
            with self.subTest(text=text):
                result = self.simulate(self.response_body(text))
                self.assertFalse(result.ok)
                self.assertIsNone(result.draft)
                self.assertEqual(result.issue.code, "invalid_json")

    def test_invalid_shapes_are_blocked_before_resolver(self):
        missing_field = deepcopy(self.closure)
        del missing_field["operations"][0]["rules"][0]["bound"]
        wrong_type = deepcopy(self.closure)
        wrong_type["operations"][0]["rules"][0]["bound"]["amount"]["value"] = "zero"
        unknown_field = deepcopy(self.closure)
        unknown_field["approved"] = True
        invalid_action = deepcopy(self.closure)
        invalid_action["operations"][0]["action"] = "execute_code"
        for draft in ([], {}, missing_field, wrong_type, unknown_field, invalid_action):
            with self.subTest(draft=draft):
                result = self.simulate(self.response_body(json.dumps(draft)))
                self.assertEqual(result.issue.code, "schema_mismatch")
                self.assertIsNone(result.draft)
                self.assertIsNotNone(result.issue.field)

    def test_refusal_is_distinct_from_a_business_decline(self):
        body = self.response_body("")
        body["output"][0]["content"] = [{"type": "refusal", "refusal": "Private refusal text"}]
        result = self.simulate(body)
        self.assertEqual(result.issue.code, "model_refusal")
        self.assertIsNone(result.draft)
        self.assertNotIn("Private refusal text", repr(result))

    def test_incomplete_response_never_uses_its_partial_json(self):
        body = self.response_body(json.dumps(self.closure))
        body["status"] = "incomplete"
        body["incomplete_details"] = {"reason": "max_output_tokens"}
        result = self.simulate(body)
        self.assertEqual(result.issue.code, "incomplete_response")
        self.assertIsNone(result.draft)

    def test_missing_output_and_unexpected_tool_output_are_rejected(self):
        for output in (None, [{"type": "function_call", "name": "unrequested",
                               "call_id": "call_1", "arguments": "{}", "id": "fc_1"}]):
            with self.subTest(output=output):
                body = self.response_body("")
                body["output"] = output
                result = self.simulate(body)
                self.assertEqual(result.issue.code, "unexpected_output")

    def test_http_errors_have_safe_distinct_codes(self):
        codes = {
            400: "request_rejected", 401: "authentication_error", 403: "access_denied",
            429: "rate_limit", 500: "service_error",
        }
        for status, expected in codes.items():
            with self.subTest(status=status):
                def handler(request):
                    return httpx2.Response(status, json={"error": {
                        "message": "SECRET test-key document text", "type": "error",
                    }})
                result = interpret(self.briefing, client=self.client(handler),
                                   model="test-model", max_retries=0)
                self.assertEqual(result.issue.code, expected)
                self.assertNotIn("SECRET", repr(result))
                self.assertIsNone(result.draft)

    def test_timeout_and_connection_failures_are_distinct(self):
        for exception, expected in (
            (httpx2.ReadTimeout, "api_timeout"), (httpx2.ConnectError, "connection_error"),
        ):
            with self.subTest(expected=expected):
                def handler(request):
                    raise exception("SECRET", request=request)
                result = interpret(self.briefing, client=self.client(handler),
                                   model="test-model", max_retries=0)
                self.assertEqual(result.issue.code, expected)
                self.assertNotIn("SECRET", repr(result))

    def test_transient_failure_retries_once_with_identical_input(self):
        requests = []

        def handler(request):
            requests.append(json.loads(request.content))
            if len(requests) == 1:
                return httpx2.Response(503, json={"error": {"message": "Busy"}})
            return httpx2.Response(200, json=self.response_body(json.dumps(self.closure)))

        result = interpret(self.briefing, client=self.client(handler), model="test-model", max_retries=1)
        self.assertTrue(result.ok)
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0], requests[1])

    def test_missing_configuration_never_calls_api(self):
        with patch.dict(os.environ, {}, clear=True):
            result = interpret(self.briefing)
            self.assertEqual(result.issue.code, "configuration_error")
            result = interpret(self.briefing, model="test-model")
            self.assertEqual(result.issue.code, "configuration_error")

    def test_environment_model_is_used_and_request_limits_are_checked(self):
        client = self.client(lambda request: httpx2.Response(
            200, json=self.response_body(json.dumps(self.closure))
        ))
        with patch.dict(os.environ, {"OPENAI_MODEL": "test-env-model"}):
            result = interpret(self.briefing, client=client)
        self.assertEqual(result.model, "test-env-model")
        self.assertTrue(result.ok)
        for limits in ({"max_retries": 2}, {"max_output_tokens": 0},
                       {"timeout_seconds": 0}, {"timeout_seconds": float("inf")}):
            with self.subTest(limits=limits):
                result = interpret(self.briefing, client=client, model="test-model", **limits)
                self.assertEqual(result.issue.code, "configuration_error")

    def test_validated_draft_can_be_resolved_by_existing_module(self):
        from rulecast.resolver import Catalog, resolve

        result = self.simulate(self.response_body(json.dumps(self.closure)))
        self.assertTrue(result.ok)
        resolution = resolve(
            result.draft, Catalog.load(str(ROOT / "challenge/data/db.sqlite")),
            evidence_ids=self.briefing.payload["sources"],
        )
        self.assertTrue(resolution.ok, resolution.problems)
        self.assertEqual(resolution.adds[0].scope_ids["suppliers"], [5])
        self.assertEqual(resolution.adds[0].weeks, (4, 5, 6))

    def test_semantic_errors_still_belong_to_resolver(self):
        from rulecast.resolver import Catalog, resolve

        draft = deepcopy(self.closure)
        draft["operations"][0]["source_refs"] = ["missing-evidence"]
        result = self.simulate(self.response_body(json.dumps(draft)))
        self.assertTrue(result.ok)
        resolution = resolve(
            result.draft, Catalog.load(str(ROOT / "challenge/data/db.sqlite")),
            evidence_ids=self.briefing.payload["sources"],
        )
        self.assertFalse(resolution.ok)
        self.assertTrue(any(problem.code == "invalid_draft" for problem in resolution.problems))

    def test_invalid_configured_schema_is_not_sent(self):
        result = interpret(replace(self.briefing, schema={"type": "invalid"}),
                           model="test-model")
        self.assertEqual(result.issue.code, "invalid_schema")


if __name__ == "__main__":
    unittest.main()
