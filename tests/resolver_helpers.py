"""Shared inputs and comparisons for the resolver tests."""

from functools import lru_cache
import json
from pathlib import Path

from rulecast.resolver import Catalog

ROOT = Path(__file__).resolve().parents[1]
KIT = ROOT / "challenge"
DB = KIT / "data" / "db.sqlite"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "resolver_drafts"

try:
    import jsonschema
except ImportError:
    jsonschema = None


@lru_cache(maxsize=1)
def catalog() -> Catalog:
    return Catalog.load(str(DB))


@lru_cache(maxsize=1)
def _her_drafts() -> dict:
    examples = json.loads((ROOT / "contracts" / "examples" / "openai_rule_drafts.json").read_text(encoding="utf-8"))
    return {entry["example"]: entry["draft"] for entry in examples}


def her_draft(name: str) -> dict:
    return json.loads(json.dumps(_her_drafts()[name]))


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def _validator():
    schema = json.loads((ROOT / "contracts" / "openai_rule_draft.schema.json").read_text(encoding="utf-8"))
    return jsonschema.Draft202012Validator(schema)


def schema_errors(draft: dict) -> list[str]:
    return [error.message for error in _validator().iter_errors(draft)]


def case_turn(case_id: str, turn: int) -> dict:
    case = json.loads((KIT / "examples" / "cases" / f"{case_id}.json").read_text(encoding="utf-8"))
    return case["turns"][turn - 1]


def assert_checks_equal(test, got: tuple, want: list, label: str) -> None:
    test.assertEqual([c["type"] for c in got], [c["type"] for c in want], label)
    for mine, theirs in zip(got, want):
        if "items" in theirs:
            mine_items = [tuple(i) for i in mine["items"]]
            test.assertEqual(len(mine_items), len(set(mine_items)), f"{label}: duplicate items")
            extra = sorted(set(mine_items) - {tuple(i) for i in theirs["items"]})
            missing = sorted({tuple(i) for i in theirs["items"]} - set(mine_items))
            test.assertEqual((extra[:5], missing[:5]), ([], []), f"{label}: extra / missing items")
            test.assertEqual(len(mine_items), len(theirs["items"]), label)
        else:
            test.assertEqual(mine, theirs, label)
