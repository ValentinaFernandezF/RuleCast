"""Rule store in the planning database: rulecast_* tables only, never the kit's tables."""

from contextlib import closing, contextmanager
from dataclasses import dataclass
import json
import sqlite3
from hashlib import sha256
from uuid import uuid4

from rulecast.resolver.models import ResolvedRule, rule_intent
from rulecast.resolver.serialization import dump_resolved_rule, load_resolved_rule

TABLES = ("rulecast_rule", "rulecast_change_set")
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS rulecast_change_set ("
    " id INTEGER PRIMARY KEY AUTOINCREMENT, status TEXT NOT NULL, planner_text TEXT NOT NULL,"
    " files TEXT NOT NULL, removes TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS rulecast_rule ("
    " row INTEGER PRIMARY KEY AUTOINCREMENT, rule_id TEXT UNIQUE, change_set INTEGER NOT NULL,"
    " status TEXT NOT NULL, planner_text TEXT NOT NULL, files TEXT NOT NULL, draft_rule TEXT NOT NULL,"
    " summary TEXT NOT NULL, replaces TEXT NOT NULL, replaced_by TEXT, resolved_rule TEXT)",
    "CREATE TABLE IF NOT EXISTS rulecast_store_state (id INTEGER PRIMARY KEY CHECK (id = 1), epoch TEXT NOT NULL)",
)
PENDING, ACTIVE, REPLACED, REMOVED, DISCARDED, APPROVED = (
    "pending", "active", "replaced", "removed", "discarded", "approved")


@dataclass(frozen=True)
class StoredRule:
    rule_id: str
    status: str
    planner_text: str
    files: tuple[str, ...]
    draft_rule: dict
    summary: str
    replaces: tuple[str, ...]
    replaced_by: str | None
    # NULL is permitted only for rows that predate the additive migration.
    resolved_rule: ResolvedRule | None = None


@dataclass(frozen=True)
class ApprovedChange:
    added: tuple[str, ...]
    removed: tuple[str, ...]


class DuplicateRuleError(ValueError):
    """A proposal would activate a rule that is already in effect."""


class RuleStore:
    """Persist original drafts and versioned resolved requirements, pending until approval."""

    def __init__(self, database_path: str):
        self.database_path = str(database_path)
        with self._connect() as connection:
            # Serialize initialization so two callers cannot race the ADD COLUMN.
            connection.execute("BEGIN IMMEDIATE")
            for statement in _SCHEMA:
                connection.execute(statement)
            columns = {row[1] for row in connection.execute("PRAGMA table_info(rulecast_rule)")}
            if "resolved_rule" not in columns:
                # Preserve all old rules/statuses; the engine must refresh NULL results.
                connection.execute("ALTER TABLE rulecast_rule ADD COLUMN resolved_rule TEXT")
            connection.execute("INSERT OR IGNORE INTO rulecast_store_state VALUES (1, ?)", (uuid4().hex,))

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(self.database_path)) as connection:
            connection.row_factory = sqlite3.Row
            with connection:
                yield connection

    def add_pending(self, resolution, planner_text: str = "", files=()) -> int:
        """Replace any pending change set by this resolution (which must have no problems)."""
        if resolution.problems:
            raise ValueError("A resolution with problems cannot become pending.")
        if not resolution.adds and not resolution.removes:
            raise ValueError("A change set needs at least one rule to add or remove.")
        # Validate all additions before discarding an earlier pending proposal.
        additions = [(rule, dump_resolved_rule(rule)) for rule in resolution.adds]
        files = json.dumps(list(files))
        with self._connect() as connection:
            connection.execute("UPDATE rulecast_change_set SET status = ? WHERE status = ?", (DISCARDED, PENDING))
            connection.execute("UPDATE rulecast_rule SET status = ? WHERE status = ?", (DISCARDED, PENDING))
            change_set = connection.execute(
                "INSERT INTO rulecast_change_set (status, planner_text, files, removes) VALUES (?, ?, ?, ?)",
                (PENDING, planner_text, files, json.dumps([r.rule_id for r in resolution.removes]))).lastrowid
            for rule, resolved_json in additions:
                connection.execute(
                    "INSERT INTO rulecast_rule "
                    "(change_set, status, planner_text, files, draft_rule, summary, replaces, resolved_rule)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (change_set, PENDING, planner_text, files, json.dumps(rule.draft_rule, sort_keys=True),
                     rule.summary, "[]", resolved_json))
        return change_set

    def pending_id(self) -> int | None:
        """The id of the pending change set, or None."""
        with self._connect() as connection:
            row = connection.execute("SELECT id FROM rulecast_change_set WHERE status = ?", (PENDING,)).fetchone()
        return None if row is None else row[0]

    def approve(self) -> ApprovedChange | None:
        """Activate the pending change set in one transaction; None when nothing is pending."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            change_set = connection.execute(
                "SELECT id, removes FROM rulecast_change_set WHERE status = ?", (PENDING,)).fetchone()
            if change_set is None:
                return None
            removes = json.loads(change_set["removes"])
            active = {row["rule_id"]: rule_intent(json.loads(row["draft_rule"])) for row in connection.execute(
                "SELECT rule_id, draft_rule FROM rulecast_rule WHERE status = ?", (ACTIVE,))}
            missing = set(removes).difference(active)
            if missing:
                raise RuntimeError(f"Rules {sorted(missing)} are no longer active.")
            additions = connection.execute(
                "SELECT row, draft_rule FROM rulecast_rule WHERE change_set = ? ORDER BY row",
                (change_set["id"],)).fetchall()
            kept = {rule_id: intent for rule_id, intent in active.items() if rule_id not in removes}
            new_intents = []
            for addition in additions:
                intent = rule_intent(json.loads(addition["draft_rule"]))
                matching_id = next((rule_id for rule_id, existing in kept.items() if existing == intent), None)
                if matching_id is not None:
                    raise DuplicateRuleError(f"This rule is already active ({matching_id}). The plan is unchanged.")
                if intent in new_intents:
                    raise DuplicateRuleError("This proposal contains the same rule twice. The plan is unchanged.")
                new_intents.append(intent)
            number = connection.execute(
                "SELECT COALESCE(MAX(CAST(SUBSTR(rule_id, 2) AS INTEGER)), 0) FROM rulecast_rule").fetchone()[0]
            added = []
            for addition in additions:
                number += 1
                added.append(f"R{number}")
                connection.execute("UPDATE rulecast_rule SET rule_id = ?, status = ?, replaces = ? WHERE row = ?",
                                   (added[-1], ACTIVE, json.dumps(removes), addition["row"]))
            status = REPLACED if added else REMOVED
            for rule_id in removes:
                connection.execute("UPDATE rulecast_rule SET status = ?, replaced_by = ? WHERE rule_id = ?",
                                   (status, added[0] if added else None, rule_id))
            connection.execute("UPDATE rulecast_change_set SET status = ? WHERE id = ?", (APPROVED, change_set["id"]))
        return ApprovedChange(tuple(added), tuple(removes))

    def list_active(self) -> list[StoredRule]:
        with self._connect() as connection:
            return self._list_active(connection)

    def _list_active(self, connection) -> list[StoredRule]:
        rows = connection.execute("SELECT * FROM rulecast_rule WHERE status = ? ORDER BY row", (ACTIVE,)).fetchall()
        result = []
        for row in rows:
            draft = json.loads(row["draft_rule"])
            resolved = load_resolved_rule(row["resolved_rule"]) if row["resolved_rule"] is not None else None
            if resolved is not None and (resolved.draft_rule != draft or resolved.summary != row["summary"]):
                raise ValueError(f"Stored rule {row['rule_id']} has inconsistent draft/resolution data.")
            result.append(StoredRule(
                row["rule_id"], row["status"], row["planner_text"], tuple(json.loads(row["files"])),
                draft, row["summary"], tuple(json.loads(row["replaces"])), row["replaced_by"], resolved))
        return result

    @staticmethod
    def _state_token(connection) -> str:
        return sha256("\n".join(connection.iterdump()).encode("utf-8")).hexdigest()

    def resolution_snapshot(self) -> dict:
        from rulecast.resolver import Catalog
        with self._connect() as connection:
            connection.execute("BEGIN")
            tables = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            facts = []
            if "rulecast_conversation_state" in tables:
                row = connection.execute("SELECT context_json FROM rulecast_conversation_state WHERE id = 1").fetchone()
                if row:
                    facts = json.loads(row[0]).get("confirmed_facts", [])
            return {"catalog": Catalog.capture(connection), "active_rules": self._list_active(connection),
                    "state_token": self._state_token(connection), "confirmed_facts": facts}

    def refresh_resolutions(self, updates: dict[str, ResolvedRule], *, expected_token: str) -> None:
        from rulecast.resolver import Catalog
        encoded = {key: dump_resolved_rule(rule) for key, rule in updates.items()}
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if self._state_token(connection) != expected_token:
                raise ValueError("Rule store or scenario changed; capture a new snapshot before refreshing.")
            active = {rule.rule_id: rule for rule in self._list_active(connection)}
            from rulecast.planning.data import prepare_data
            facts = []
            tables = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            if "rulecast_conversation_state" in tables:
                row = connection.execute("SELECT context_json FROM rulecast_conversation_state WHERE id = 1").fetchone()
                if row:
                    facts = json.loads(row[0]).get("confirmed_facts", [])
            fingerprint = prepare_data({"catalog": Catalog.capture(connection)},
                                       [r.resolved_rule for r in active.values() if r.resolved_rule is not None],
                                       facts).catalog.fingerprint()
            for key, rule in updates.items():
                if key not in active or rule.draft_rule != active[key].draft_rule or not rule.is_current(fingerprint):
                    raise ValueError("A refreshed resolution must match the current active draft and catalog.")
                connection.execute("UPDATE rulecast_rule SET resolved_rule = ?, summary = ? WHERE rule_id = ?",
                                   (encoded[key], rule.summary, key))

    def reset(self) -> None:
        """Empty the store; ids restart at R1. Restoring the kit data is the server's job."""
        with self._connect() as connection:
            for table in TABLES:
                connection.execute(f"DROP TABLE IF EXISTS {table}")
            for statement in _SCHEMA:
                connection.execute(statement)
            connection.execute("UPDATE rulecast_store_state SET epoch = ? WHERE id = 1", (uuid4().hex,))
