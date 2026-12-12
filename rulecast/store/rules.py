"""Rule store in the planning database: rulecast_* tables only, never the kit's tables."""

from contextlib import closing, contextmanager
from dataclasses import dataclass
import json
import sqlite3

TABLES = ("rulecast_rule", "rulecast_change_set")
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS rulecast_change_set ("
    " id INTEGER PRIMARY KEY AUTOINCREMENT, status TEXT NOT NULL, planner_text TEXT NOT NULL,"
    " files TEXT NOT NULL, removes TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS rulecast_rule ("
    " row INTEGER PRIMARY KEY AUTOINCREMENT, rule_id TEXT UNIQUE, change_set INTEGER NOT NULL,"
    " status TEXT NOT NULL, planner_text TEXT NOT NULL, files TEXT NOT NULL, draft_rule TEXT NOT NULL,"
    " summary TEXT NOT NULL, replaces TEXT NOT NULL, replaced_by TEXT)",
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


@dataclass(frozen=True)
class ApprovedChange:
    added: tuple[str, ...]
    removed: tuple[str, ...]


class RuleStore:
    """add_pending -> approve -> list_active; reset empties everything. Stores draft rules, not units."""

    def __init__(self, database_path: str):
        self.database_path = str(database_path)
        with self._connect() as connection:
            for statement in _SCHEMA:
                connection.execute(statement)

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
        files = json.dumps(list(files))
        with self._connect() as connection:
            connection.execute("UPDATE rulecast_change_set SET status = ? WHERE status = ?", (DISCARDED, PENDING))
            connection.execute("UPDATE rulecast_rule SET status = ? WHERE status = ?", (DISCARDED, PENDING))
            change_set = connection.execute(
                "INSERT INTO rulecast_change_set (status, planner_text, files, removes) VALUES (?, ?, ?, ?)",
                (PENDING, planner_text, files, json.dumps([r.rule_id for r in resolution.removes]))).lastrowid
            for rule in resolution.adds:
                connection.execute(
                    "INSERT INTO rulecast_rule (change_set, status, planner_text, files, draft_rule, summary, replaces)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (change_set, PENDING, planner_text, files, json.dumps(rule.draft_rule, sort_keys=True),
                     rule.summary, "[]"))
        return change_set

    def approve(self) -> ApprovedChange | None:
        """Activate the pending change set in one transaction; None when nothing is pending."""
        with self._connect() as connection:
            change_set = connection.execute(
                "SELECT id, removes FROM rulecast_change_set WHERE status = ?", (PENDING,)).fetchone()
            if change_set is None:
                return None
            removes = json.loads(change_set["removes"])
            active = {row[0] for row in connection.execute(
                "SELECT rule_id FROM rulecast_rule WHERE status = ?", (ACTIVE,))}
            if not set(removes) <= active:
                raise RuntimeError(f"Rules {sorted(set(removes) - active)} are no longer active.")
            number = connection.execute(
                "SELECT COALESCE(MAX(CAST(SUBSTR(rule_id, 2) AS INTEGER)), 0) FROM rulecast_rule").fetchone()[0]
            added = []
            for (row,) in connection.execute(
                    "SELECT row FROM rulecast_rule WHERE change_set = ? ORDER BY row", (change_set["id"],)).fetchall():
                number += 1
                added.append(f"R{number}")
                connection.execute("UPDATE rulecast_rule SET rule_id = ?, status = ?, replaces = ? WHERE row = ?",
                                   (added[-1], ACTIVE, json.dumps(removes), row))
            status = REPLACED if added else REMOVED
            for rule_id in removes:
                connection.execute("UPDATE rulecast_rule SET status = ?, replaced_by = ? WHERE rule_id = ?",
                                   (status, added[0] if added else None, rule_id))
            connection.execute("UPDATE rulecast_change_set SET status = ? WHERE id = ?", (APPROVED, change_set["id"]))
        return ApprovedChange(tuple(added), tuple(removes))

    def list_active(self) -> list[StoredRule]:
        with self._connect() as connection:
            rows = connection.execute("SELECT * FROM rulecast_rule WHERE status = ? ORDER BY row", (ACTIVE,)).fetchall()
        return [StoredRule(row["rule_id"], row["status"], row["planner_text"], tuple(json.loads(row["files"])),
                           json.loads(row["draft_rule"]), row["summary"], tuple(json.loads(row["replaces"])),
                           row["replaced_by"]) for row in rows]

    def reset(self) -> None:
        """Empty the store; ids restart at R1. Restoring the kit data is the server's job."""
        with self._connect() as connection:
            for table in TABLES:
                connection.execute(f"DROP TABLE IF EXISTS {table}")
            for statement in _SCHEMA:
                connection.execute(statement)
