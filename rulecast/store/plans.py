"""Plan store in the planning database: the candidate plan of the pending change set and the published plan."""

from contextlib import closing, contextmanager
import json
import sqlite3

_SCHEMA = "CREATE TABLE IF NOT EXISTS rulecast_plan (name TEXT PRIMARY KEY, change_set INTEGER, plan TEXT NOT NULL)"
CANDIDATE, PUBLISHED = "candidate", "published"


class PlanStore:
    def __init__(self, database_path: str):
        self.database_path = str(database_path)
        with self._connect() as connection:
            connection.execute(_SCHEMA)

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(self.database_path)) as connection:
            with connection:
                yield connection

    def _put(self, name: str, plan: dict, change_set: int | None = None) -> None:
        with self._connect() as connection:
            connection.execute("INSERT OR REPLACE INTO rulecast_plan VALUES (?, ?, ?)",
                               (name, change_set, json.dumps(plan)))

    def _get(self, name: str) -> tuple[dict, int | None] | None:
        with self._connect() as connection:
            row = connection.execute("SELECT plan, change_set FROM rulecast_plan WHERE name = ?", (name,)).fetchone()
        return None if row is None else (json.loads(row[0]), row[1])

    def save_candidate(self, change_set: int, plan: dict) -> None:
        self._put(CANDIDATE, plan, change_set)

    def candidate(self, change_set: int) -> dict | None:
        """The candidate of exactly this change set (an older one never goes live)."""
        found = self._get(CANDIDATE)
        return found[0] if found and found[1] == change_set else None

    def publish(self, plan: dict) -> None:
        self._put(PUBLISHED, plan)
        with self._connect() as connection:
            connection.execute("DELETE FROM rulecast_plan WHERE name = ?", (CANDIDATE,))

    def published(self) -> dict | None:
        found = self._get(PUBLISHED)
        return found[0] if found else None

    def reset(self) -> None:
        with self._connect() as connection:
            connection.execute("DELETE FROM rulecast_plan")
