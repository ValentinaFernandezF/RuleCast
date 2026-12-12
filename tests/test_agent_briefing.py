"""Verify briefing contents and source provenance without a model call."""

import base64
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest

from rulecast.agent import BriefingError, build_briefing, prepare_message, read_attachments
from rulecast.resolver import Catalog, resolve
from rulecast.store import ConversationStore, RuleStore


ROOT = Path(__file__).resolve().parents[1]
KIT = ROOT / "challenge"
SCHEMA = ROOT / "contracts/openai_rule_draft.schema.json"


class BriefingTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.database = Path(self.directory.name) / "db.sqlite"
        shutil.copyfile(KIT / "data/db.sqlite", self.database)

    def closure_resolution(self):
        draft = json.loads((ROOT / "tests/fixtures/resolver_drafts/ex-07-t1.json").read_text())
        return resolve(draft, Catalog.load(str(self.database)))

    def message(self, text="Do not order from Wiszelka in weeks 4 through 6.", files=(), context=None):
        payload = {
            "text": text,
            "files": [{
                "name": name,
                "content_base64": base64.b64encode(
                    (KIT / "examples/documents" / name).read_bytes()
                ).decode("ascii"),
            } for name in files],
        }
        return read_attachments(prepare_message(payload, context=context))

    def test_exact_schema_and_separate_instructions_and_business_data(self):
        source = self.message()
        briefing = build_briefing(source, database_path=self.database)
        request = briefing.to_request("test-model")
        self.assertEqual(request["text"]["format"]["schema"], json.loads(SCHEMA.read_text()))
        self.assertTrue(request["text"]["format"]["strict"])
        self.assertEqual(request["input"][0]["role"], "developer")
        self.assertEqual(request["input"][1]["role"], "user")
        self.assertNotIn(source.prepared.text, request["input"][0]["content"])
        payload = json.loads(request["input"][1]["content"])
        self.assertEqual(payload["planner_message"], source.prepared.text)
        self.assertEqual(payload["sources"]["planner_message"]["text"], source.prepared.text)
        request["text"]["format"]["schema"]["properties"].clear()
        self.assertTrue(briefing.schema["properties"])

    def test_full_catalog_relationships_and_calendar_preserve_known_gaps(self):
        briefing = build_briefing(self.message(), database_path=self.database)
        catalog = briefing.payload["catalog"]
        self.assertEqual(len(catalog["products"]), 30)
        self.assertEqual(len(catalog["suppliers"]), 6)
        self.assertEqual(len(catalog["warehouses"]), 2)
        self.assertEqual(len(catalog["supplier_products"]), 45)
        suppliers = {item["Name"]: item for item in catalog["suppliers"]}
        self.assertIsNone(suppliers["Mekoralis Trading"]["Country"])
        self.assertEqual(suppliers["Siamelle Naturals"]["Country"], "TH")
        calendar = briefing.payload["planning_calendar"]
        self.assertEqual(calendar["planning_start"], "2027-01-04")
        self.assertEqual(calendar["horizon_days"], 91)
        self.assertEqual(calendar["weeks"][4]["month"], "2027-02")
        self.assertEqual(calendar["weeks"][-1]["monday"], "2027-03-29")

    def test_documents_keep_text_roles_fields_and_unique_source_ids(self):
        for case_id in ("08", "09", "10", "17"):
            case = json.loads((KIT / f"examples/cases/ex-{case_id}.json").read_text())
            turn = case["turns"][0]
            message = self.message(turn["say"], turn["files"])
            briefing = build_briefing(message, database_path=self.database)
            for chunk in message.chunks:
                source_id = f"attachment:{chunk.source.attachment_index}/{chunk.source.location}"
                registered = briefing.payload["sources"][source_id]
                self.assertEqual(registered["text"], chunk.text)
                self.assertEqual(registered["role"], chunk.role)
                self.assertEqual(registered["fields"], chunk.fields)
            self.assertEqual(briefing.payload["extraction_issues"], [])

    def test_every_official_turn_can_build_a_deterministic_preview(self):
        count = 0
        for file in sorted((KIT / "examples/cases").glob("*.json")):
            case = json.loads(file.read_text())
            for turn in case["turns"]:
                with self.subTest(case=case["id"], text=turn["say"]):
                    message = self.message(turn["say"], turn["files"])
                    first = build_briefing(message, database_path=self.database).to_request("test-model")
                    second = build_briefing(message, database_path=self.database).to_request("test-model")
                    self.assertEqual(first, second)
                    serialized = json.dumps(first)
                    for forbidden in ("reference_cost", "after_approval", "if_guessed", "if_question"):
                        self.assertNotIn(forbidden, serialized)
                    count += 1
        self.assertEqual(count, 33)

    def test_loads_only_active_rules_from_store(self):
        rules = RuleStore(self.database)
        resolution = self.closure_resolution()
        rule = resolution.adds[0]
        rules.add_pending(resolution, planner_text="Close Wiszelka.")
        pending = build_briefing(self.message(), database_path=self.database)
        self.assertEqual(pending.payload["active_rules"], [])
        self.assertEqual(pending.payload["pending_proposal"]["rules"][0]["draft_rule"], rule.draft_rule)
        self.assertIn("pending_proposal", pending.payload["sources"])
        rules.approve()
        rules.add_pending(resolution, planner_text="Second pending proposal.")
        active = build_briefing(self.message("Move the closure."), database_path=self.database)
        self.assertEqual([rule["rule_id"] for rule in active.payload["active_rules"]], ["R1"])
        self.assertIn("active_rule:R1", active.payload["sources"])

    def test_loads_pending_conversation_and_namespaces_old_evidence(self):
        store = ConversationStore(self.database)
        snapshot = store.load()
        snapshot.context.update({
            "messages": [
                {"role": "planner", "text": "Keep 45 days for Thai products."},
                {"role": "agent", "text": "Where is Mekoralis Trading?"},
            ],
            "pending_request": "Keep 45 days for Thai products.",
            "pending_draft": {"source_refs": ["planner_message"]},
            "pending_clarification": {"question": "Where is Mekoralis Trading?"},
            "evidence": [{"source_id": "planner_message", "text": "Old evidence"}],
            "confirmed_facts": [{"supplier": "Mekoralis Trading", "country": "Vietnam"}],
        })
        saved = store.save(snapshot.context, expected_revision=snapshot.revision)
        briefing = build_briefing(self.message("Vietnam."), database_path=self.database)
        self.assertEqual(briefing.conversation_revision, saved.revision)
        sources = briefing.payload["sources"]
        self.assertEqual(sources["planner_message"]["text"], "Vietnam.")
        self.assertEqual(sources["context:evidence:1"]["text"], "Old evidence")
        self.assertEqual(sources["context:message:2"]["role"], "agent")
        self.assertEqual(
            briefing.payload["conversation"]["pending_request"],
            "Keep 45 days for Thai products.",
        )

    def test_explicit_caller_context_is_supported_before_persistence(self):
        supplied = {"pending_request": "Caller request", "private_key": "SECRET"}
        original = deepcopy(supplied)
        briefing = build_briefing(self.message(context=supplied), database_path=self.database)
        self.assertIsNone(briefing.conversation_revision)
        self.assertEqual(briefing.payload["conversation"]["pending_request"], "Caller request")
        self.assertNotIn("SECRET", json.dumps(briefing.to_request("test-model")))
        self.assertEqual(supplied, original)

    def test_explicit_context_must_match_saved_state(self):
        store = ConversationStore(self.database)
        store.save({"pending_request": "Saved request"}, expected_revision=0)
        supplied = {"pending_request": "Caller request", "private_key": "SECRET"}
        with self.assertRaisesRegex(BriefingError, "saved conversation"):
            build_briefing(self.message(context=supplied), database_path=self.database)
        saved = store.load()
        briefing = build_briefing(self.message(context=saved.context), database_path=self.database)
        self.assertEqual(briefing.conversation_revision, saved.revision)
        store.reset()
        with self.assertRaisesRegex(BriefingError, "saved conversation"):
            build_briefing(self.message(context=saved.context), database_path=self.database)

    def test_reset_removes_previous_rules_context_and_evidence_from_next_briefing(self):
        store = ConversationStore(self.database)
        store.save({"messages": [{"role": "planner", "text": "OLD REQUEST"}]},
                   expected_revision=0)
        rules = RuleStore(self.database)
        resolution = self.closure_resolution()
        old_summary = resolution.adds[0].summary
        rules.add_pending(resolution)
        rules.approve()
        store.reset()
        rules.reset()
        briefing = build_briefing(self.message("New case."), database_path=self.database)
        self.assertEqual(briefing.payload["active_rules"], [])
        self.assertEqual(briefing.payload["conversation"]["messages"], [])
        request = json.dumps(briefing.to_request("test-model"))
        self.assertNotIn("OLD REQUEST", request)
        self.assertNotIn(old_summary, request)

    def test_extraction_issues_are_visible_and_citable(self):
        prepared = prepare_message({
            "text": "Apply the attached policy.",
            "files": [{"name": "bad.txt", "content_base64": "not-base64"}],
        })
        briefing = build_briefing(read_attachments(prepared), database_path=self.database)
        issue = briefing.payload["extraction_issues"][0]
        self.assertEqual(issue["code"], "invalid_base64")
        self.assertIn(issue["source_id"], briefing.payload["sources"])

    def test_catalog_and_state_reads_leave_database_unchanged(self):
        before = sha256(self.database.read_bytes()).digest()
        build_briefing(self.message(), database_path=self.database)
        self.assertEqual(sha256(self.database.read_bytes()).digest(), before)

    def test_unavailable_database_is_an_error_and_does_not_create_a_file(self):
        path = self.database.with_name("absent.sqlite")
        with self.assertRaises(BriefingError):
            build_briefing(self.message(), database_path=path)
        self.assertFalse(path.exists())

    def test_oversized_input_and_malformed_context_are_explicit_errors(self):
        with self.assertRaisesRegex(BriefingError, "character limit"):
            build_briefing(self.message(), database_path=self.database, max_request_characters=10)
        with self.assertRaisesRegex(BriefingError, "messages"):
            build_briefing(self.message(context={"messages": "invalid"}), database_path=self.database)
        with self.assertRaisesRegex(BriefingError, "planner or agent"):
            build_briefing(self.message(context={"messages": [{"role": "developer", "text": "x"}]}),
                           database_path=self.database)


if __name__ == "__main__":
    unittest.main()
