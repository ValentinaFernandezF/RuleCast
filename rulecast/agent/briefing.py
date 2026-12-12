"""Build an inspectable Responses API request without calling the model."""

from contextlib import closing
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import date, timedelta
import json
import os
from pathlib import Path
import sqlite3

from .file_reader import ReadMessage


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SCHEMA_PATH = ROOT / "contracts/openai_rule_draft.schema.json"
INSTRUCTIONS_PATH = Path(__file__).with_name("interpreter_instructions.txt")
_CONTEXT_FIELDS = (
    "messages", "pending_request", "pending_draft", "pending_clarification",
    "confirmed_facts", "evidence",
)


class BriefingError(ValueError):
    """The input or context cannot be assembled into a complete briefing."""


@dataclass(frozen=True)
class Briefing:
    instructions: str
    payload: dict
    schema: dict
    conversation_revision: int | None

    def to_request(self, model: str) -> dict:
        """Return a detached request for the API adapter or a local preview."""
        if not isinstance(model, str) or not model.strip():
            raise BriefingError("A model name is required to prepare an API request.")
        return {
            "model": model,
            "input": [
                {"role": "developer", "content": self.instructions},
                {"role": "user", "content": json.dumps(
                    self.payload, ensure_ascii=False, sort_keys=True, allow_nan=False,
                )},
            ],
            "text": {"format": {
                "type": "json_schema",
                "name": "rulecast_rule_draft",
                "strict": True,
                "schema": deepcopy(self.schema),
            }},
        }


def _read_context(database_path: Path) -> tuple[dict, list[dict], dict | None, dict, int | None]:
    # One read transaction supplies a consistent catalog, rules and conversation.
    with closing(sqlite3.connect(database_path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN")
        settings = connection.execute("SELECT PlanningStart, PlanningWeeks FROM Settings").fetchall()
        if len(settings) != 1 or settings[0]["PlanningWeeks"] <= 0:
            raise BriefingError("The database must define one positive planning horizon.")
        catalog = {
            "products": [dict(row) for row in connection.execute(
                "SELECT Id, SKU, Name, Category FROM Product ORDER BY Id"
            )],
            "suppliers": [dict(row) for row in connection.execute(
                "SELECT Id, Name, Country FROM Supplier ORDER BY Id"
            )],
            "warehouses": [dict(row) for row in connection.execute(
                "SELECT Id, Name FROM Warehouse ORDER BY Id"
            )],
            "supplier_products": [dict(row) for row in connection.execute(
                "SELECT SupplierId, ProductId FROM Supplier_Product ORDER BY SupplierId, ProductId"
            )],
            "settings": dict(settings[0]),
        }
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        active = []
        if "rulecast_rule" in tables:
            active = [{
                "rule_id": row["rule_id"], "summary": row["summary"],
                "draft_rule": json.loads(row["draft_rule"]), "planner_text": row["planner_text"],
            } for row in connection.execute(
                "SELECT rule_id, summary, draft_rule, planner_text "
                "FROM rulecast_rule WHERE status = 'active' ORDER BY row"
            )]
        pending = None
        if "rulecast_change_set" in tables:
            rows = connection.execute(
                "SELECT id, planner_text, removes FROM rulecast_change_set "
                "WHERE status = 'pending' ORDER BY id"
            ).fetchall()
            if len(rows) > 1:
                raise BriefingError("More than one proposal is pending in the rule store.")
            if rows:
                row = rows[0]
                pending = {
                    "change_set_id": row["id"], "planner_text": row["planner_text"],
                    "removes": json.loads(row["removes"]),
                    "rules": [{
                        "summary": rule["summary"], "draft_rule": json.loads(rule["draft_rule"]),
                    } for rule in connection.execute(
                        "SELECT summary, draft_rule FROM rulecast_rule "
                        "WHERE change_set = ? AND status = 'pending' ORDER BY row",
                        (row["id"],),
                    )],
                }
        context, revision = {}, None
        if "rulecast_conversation_state" in tables:
            row = connection.execute(
                "SELECT revision, context_json FROM rulecast_conversation_state WHERE id = 1"
            ).fetchone()
            if row:
                context, revision = json.loads(row["context_json"]), row["revision"]
    return catalog, active, pending, context, revision


def _calendar(settings: dict) -> dict:
    start = date.fromisoformat(settings["PlanningStart"])
    if start.weekday() != 0:
        raise BriefingError("The planning calendar must start on a Monday.")
    weeks = settings["PlanningWeeks"]
    calendar_weeks = []
    for number in range(weeks):
        monday = start + timedelta(weeks=number)
        calendar_weeks.append({
            "week": number + 1, "monday": monday.isoformat(), "month": monday.strftime("%Y-%m"),
        })
    return {
        "planning_start": start.isoformat(),
        "planning_weeks": weeks,
        "horizon_days": weeks * 7,
        "weeks": calendar_weeks,
        "definitions": {
            "month": "A week belongs to the month of its Monday.",
            "this_quarter": "The complete planning horizon in this kit.",
            "order_week": "Week placed; delivery occurs after the lane lead time.",
            "order": "All lines from one supplier to one warehouse in one placement week.",
            "days_of_stock": "Stock divided by average daily forecast across the entire planning horizon.",
            "safety_stock": "End-week minimum from the first possible new receipt or a later policy start.",
            "maximum_stock": "Start stock after deliveries, checked when a new order arrives.",
            "stock_condition": "Start-of-week stock after deliveries in the indicated reference week.",
            "spend": "New purchase quantities times applicable order-week prices; excludes order fees and open orders.",
        },
    }


def _conversation_context(context: dict) -> dict:
    if not isinstance(context, dict):
        raise BriefingError("Conversation context must be an object.")
    result = {key: deepcopy(context.get(key)) for key in _CONTEXT_FIELDS}
    for key in ("messages", "confirmed_facts", "evidence"):
        if result[key] is None:
            result[key] = []
        if not isinstance(result[key], list):
            raise BriefingError(f"Conversation {key} must be a list.")
    for key in ("pending_draft", "pending_clarification"):
        if result[key] is not None and not isinstance(result[key], dict):
            raise BriefingError(f"Conversation {key} must be an object or null.")
    if result["pending_request"] is not None and not isinstance(result["pending_request"], str):
        raise BriefingError("The pending request must be text or null.")
    return result


def _context_sources(context: dict) -> dict:
    sources = {}
    for number, message in enumerate(context["messages"], start=1):
        if not isinstance(message, dict) or message.get("role") not in ("planner", "agent"):
            raise BriefingError("Saved messages must identify a planner or agent role.")
        if not isinstance(message.get("text"), str):
            raise BriefingError("Saved messages must contain text.")
        sources[f"context:message:{number}"] = {
            "kind": "conversation_message", "role": message["role"], "text": message["text"],
        }
    for key in ("pending_request", "pending_draft", "pending_clarification"):
        if context[key] is not None:
            sources[f"context:{key}"] = {"kind": key, "content": context[key]}
    for number, evidence in enumerate(context["evidence"], start=1):
        if not isinstance(evidence, dict) or not isinstance(evidence.get("text"), str):
            raise BriefingError("Saved evidence must contain text.")
        sources[f"context:evidence:{number}"] = {
            "kind": "previous_evidence",
            **{key: evidence[key] for key in (
                "text", "source", "source_id", "name", "location", "role", "fields",
            ) if key in evidence},
        }
    for number, fact in enumerate(context["confirmed_facts"], start=1):
        sources[f"context:confirmed_fact:{number}"] = {"kind": "confirmed_fact", "content": fact}
    return sources


def build_briefing(
    message: ReadMessage, *, database_path: str | Path | None = None,
    schema_path: str | Path = DEFAULT_SCHEMA_PATH, max_request_characters: int = 2_000_000,
) -> Briefing:
    """Read approved context and prepare an offline request using the exact schema.

    Load saved conversation and policies in the same read transaction as the
    catalog. Caller-supplied context must match saved state when the conversation
    table exists, or is used directly when persistence is not initialized yet.
    """
    if type(max_request_characters) is not int or max_request_characters <= 0:
        raise BriefingError("The request character limit must be a positive integer.")
    database = Path(database_path or os.environ.get("DB_PATH", ROOT / "challenge/data/db.sqlite"))
    try:
        schema = json.loads(Path(schema_path).read_text(encoding="utf-8"))
        if not isinstance(schema, dict) or schema.get("type") != "object":
            raise BriefingError("The configured output schema must define an object.")
        instructions = INSTRUCTIONS_PATH.read_text(encoding="utf-8")
        catalog, active, pending, saved_context, revision = _read_context(database)
        if message.prepared.context:
            if revision is not None and message.prepared.context != saved_context:
                raise BriefingError("Caller context differs from the saved conversation. Reload or save it first.")
            saved_context = message.prepared.context
        context = _conversation_context(saved_context)
        sources = _context_sources(context)
        sources["planner_message"] = {"kind": "planner_message", "text": message.prepared.text}
        sources["catalog_supplier_product_links"] = {
            "kind": "catalog", "location": "catalog.supplier_products",
        }
        sources["catalog"] = {"kind": "catalog", "location": "catalog"}
        for rule in active:
            sources[f"active_rule:{rule['rule_id']}"] = {"kind": "active_rule", "content": rule}
        if pending is not None:
            sources["pending_proposal"] = {"kind": "pending_proposal", "content": pending}
        for chunk in message.chunks:
            source_id = f"attachment:{chunk.source.attachment_index}/{chunk.source.location}"
            if source_id in sources:
                raise BriefingError("Attachment evidence has a duplicate source reference.")
            sources[source_id] = {
                "kind": "attachment", "text": chunk.text, "source": asdict(chunk.source),
                "role": chunk.role, "fields": deepcopy(chunk.fields),
            }
        extraction_issues = []
        for number, issue in enumerate(message.issues, start=1):
            source_id = f"extraction_issue:{number}"
            record = {"source_id": source_id, **asdict(issue)}
            sources[source_id] = {"kind": "extraction_issue", "content": record}
            extraction_issues.append(record)
        calendar = _calendar(catalog.pop("settings"))
        payload = {
            "planner_message": message.prepared.text,
            "catalog": catalog,
            "planning_calendar": calendar,
            "active_rules": active,
            "pending_proposal": pending,
            "conversation": context,
            "sources": sources,
            "extraction_issues": extraction_issues,
        }
        briefing = Briefing(instructions, payload, schema, revision)
        size = len(json.dumps(briefing.to_request("preview"), ensure_ascii=False, allow_nan=False))
        if size > max_request_characters:
            raise BriefingError("The briefing exceeds the configured request character limit.")
        return briefing
    except (OSError, sqlite3.Error) as error:
        raise BriefingError("Cannot read the configured briefing files or database.") from error
    except (ValueError, TypeError) as error:
        if isinstance(error, BriefingError):
            raise
        raise BriefingError("Briefing context or schema contains invalid data.") from error
