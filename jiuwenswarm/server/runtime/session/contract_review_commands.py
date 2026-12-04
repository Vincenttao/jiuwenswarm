"""Durable host messages and their resolved contract-review commands.

Callers authorize the submission and resolve its target before storing it.
Workers recheck authorization and target validity before calling orchestration.
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator


class SubmissionConflict(RuntimeError):
    """A scoped submission key was reused with different input."""


@dataclass(frozen=True, slots=True)
class ContractReviewCommand:
    message_id: str
    host_id: str
    actor_id: str
    session_id: str
    submission_key: str
    branch: str
    message: dict[str, Any]
    target: dict[str, Any]
    input_digest: str
    lease_token: str | None
    lease_until: float | None
    receipt: dict[str, Any] | None


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _record(row: sqlite3.Row) -> ContractReviewCommand:
    fields = dict(row)
    del fields["sequence"]
    for name in ("message", "target", "receipt"):
        if fields[name] is not None:
            fields[name] = json.loads(fields[name])
    return ContractReviewCommand(**fields)


class ContractReviewCommandStore:
    """One row per submitted message; only lease and receipt fields change."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._transaction() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS contract_review_commands (
                    sequence INTEGER PRIMARY KEY,
                    message_id TEXT NOT NULL UNIQUE,
                    host_id TEXT NOT NULL,
                    actor_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    submission_key TEXT NOT NULL,
                    branch TEXT NOT NULL CHECK (branch IN ('intake', 'supplement')),
                    message TEXT NOT NULL,
                    target TEXT NOT NULL,
                    input_digest TEXT NOT NULL,
                    lease_token TEXT,
                    lease_until REAL,
                    receipt TEXT,
                    UNIQUE (host_id, actor_id, session_id, submission_key)
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_contract_review_pending
                ON contract_review_commands(sequence) WHERE receipt IS NULL
            """)

    @staticmethod
    def read_scoped(
        path: Path, *, host_id: str, actor_id: str, session_id: str, message_id: str,
    ) -> ContractReviewCommand | None:
        """Read a scoped command without initializing or modifying the queue."""
        sidecars = (path.with_name(path.name + suffix) for suffix in ("-journal", "-wal", "-shm"))
        if any(candidate.is_symlink() for candidate in (path, *sidecars)) or not path.is_file():
            return None
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("""
                SELECT * FROM contract_review_commands
                WHERE host_id = ? AND actor_id = ? AND session_id = ? AND message_id = ?
            """, (host_id, actor_id, session_id, message_id)).fetchone()
            return _record(row) if row is not None else None

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=30.0)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("BEGIN IMMEDIATE")
            yield conn

    def submit(
        self,
        host_id: str,
        actor_id: str,
        session_id: str,
        submission_key: str,
        branch: str,
        message: dict[str, Any],
        target: dict[str, Any],
    ) -> ContractReviewCommand:
        scope = (host_id, actor_id, session_id, submission_key)
        if not all(isinstance(value, str) and value for value in scope):
            raise ValueError("Host, actor, session and submission key are required")
        message_json, target_json = _json(message), _json(target)
        immutable = (branch, message_json, target_json)
        with self._transaction() as conn:
            row = conn.execute("""
                SELECT * FROM contract_review_commands
                WHERE host_id = ? AND actor_id = ? AND session_id = ? AND submission_key = ?
            """, scope).fetchone()
            if row is not None:
                if immutable != (row["branch"], row["message"], row["target"]):
                    raise SubmissionConflict("Submission key already binds different input")
                return _record(row)
            if branch not in ("intake", "supplement"):
                raise ValueError("Unsupported contract review branch")
            digest = hashlib.sha256(_json(immutable).encode("utf-8")).hexdigest()
            cursor = conn.execute("""
                INSERT INTO contract_review_commands (
                    message_id, host_id, actor_id, session_id, submission_key,
                    branch, message, target, input_digest
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (uuid.uuid4().hex, *scope, *immutable, digest))
            return self._read_sequence(conn, cursor.lastrowid)

    @staticmethod
    def _read_sequence(conn: sqlite3.Connection, sequence: int) -> ContractReviewCommand:
        row = conn.execute(
            "SELECT * FROM contract_review_commands WHERE sequence = ?", (sequence,),
        ).fetchone()
        return _record(row)

    def claim(
        self, *, now: float, lease_seconds: float, branch: str | None = None,
    ) -> ContractReviewCommand | None:
        """Lease the oldest eligible record, optionally restricted to one branch."""
        until = now + lease_seconds
        if not math.isfinite(now) or not math.isfinite(until) or until <= now:
            raise ValueError("Lease must expire at a finite time after now")
        with self._transaction() as conn:
            row = conn.execute("""
                SELECT sequence FROM contract_review_commands
                WHERE receipt IS NULL AND (lease_until IS NULL OR lease_until <= ?)
                    AND (? IS NULL OR branch = ?)
                ORDER BY sequence LIMIT 1
            """, (now, branch, branch)).fetchone()
            if row is None:
                return None
            sequence = row["sequence"]
            conn.execute("""
                UPDATE contract_review_commands SET lease_token = ?, lease_until = ?
                WHERE sequence = ?
            """, (uuid.uuid4().hex, until, sequence))
            return self._read_sequence(conn, sequence)

    def complete(
        self, message_id: str, lease_token: str, receipt: dict[str, Any], *, now: float,
    ) -> bool:
        """Persist a final receipt only for the current, unexpired claimant."""
        if not math.isfinite(now):
            raise ValueError("Completion time must be finite")
        with self._transaction() as conn:
            cursor = conn.execute("""
                UPDATE contract_review_commands
                SET receipt = ?, lease_token = NULL, lease_until = NULL
                WHERE message_id = ? AND receipt IS NULL AND lease_token = ? AND lease_until > ?
            """, (_json(receipt), message_id, lease_token, now))
            return cursor.rowcount == 1
