"""Persist the current test case's conversation in an app-owned SQLite table."""

from contextlib import closing, contextmanager
from dataclasses import dataclass
import json
import sqlite3


_INITIAL_CONTEXT = json.dumps({
    "messages": [],
    "pending_request": None,
    "pending_draft": None,
    "pending_clarification": None,
    "confirmed_facts": [],
    "evidence": [],
})
_SCHEMA = """
CREATE TABLE IF NOT EXISTS rulecast_conversation_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    revision INTEGER NOT NULL CHECK (revision >= 0),
    context_json TEXT NOT NULL
)
"""


@dataclass(frozen=True)
class ConversationSnapshot:
    """Detached context and the revision needed to save its next version."""

    revision: int
    context: dict[str, object]


class StaleConversationState(RuntimeError):
    """The conversation changed after the caller loaded its snapshot."""


class ConversationStore:
    """One conversation per database, matching the official reset-per-case flow.

    The application supplies JSON-compatible context, including messages and
    extracted evidence. This store preserves it without interpreting or sending
    it to a model. Approved rules remain in RuleStore.
    """

    def __init__(self, database_path: str):
        self.database_path = str(database_path)
        with self._connect() as connection:
            connection.execute(_SCHEMA)
            connection.execute(
                "INSERT OR IGNORE INTO rulecast_conversation_state "
                "(id, revision, context_json) VALUES (1, 0, ?)",
                (_INITIAL_CONTEXT,),
            )

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(self.database_path)) as connection:
            connection.row_factory = sqlite3.Row
            with connection:
                yield connection

    def load(self) -> ConversationSnapshot:
        """Return a fresh copy; mutating it alone does not write to SQLite."""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT revision, context_json FROM rulecast_conversation_state WHERE id = 1"
            ).fetchone()
        return ConversationSnapshot(row["revision"], json.loads(row["context_json"]))

    def save(
        self, context: dict[str, object], *, expected_revision: int,
    ) -> ConversationSnapshot:
        """Atomically replace context only if the loaded revision is still current.

        Persist before making the turn's response visible. Retrying with a stale
        revision raises instead of overwriting newer answers or a reset.
        """
        if not isinstance(context, dict):
            raise TypeError("Conversation context must be a JSON object.")
        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError("Expected revision must be a nonnegative integer.")
        encoded = json.dumps(context, ensure_ascii=False, allow_nan=False)
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE rulecast_conversation_state "
                "SET context_json = ?, revision = revision + 1 "
                "WHERE id = 1 AND revision = ?",
                (encoded, expected_revision),
            )
            if cursor.rowcount != 1:
                raise StaleConversationState(
                    "Conversation changed. Reload the current state before saving this turn."
                )
        return ConversationSnapshot(expected_revision + 1, json.loads(encoded))

    def reset(self) -> None:
        """Clear case context and invalidate snapshots from before the reset."""
        with self._connect() as connection:
            connection.execute(
                "UPDATE rulecast_conversation_state "
                "SET context_json = ?, revision = revision + 1 WHERE id = 1",
                (_INITIAL_CONTEXT,),
            )
