"""Durable host-side projection of scoped contract-review events."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Iterator


_SQLITE_INT_MAX = (1 << 63) - 1
_SQLITE_INT_MIN = -(1 << 63)
_MAX_EVENT_LIMIT = 1000
_BUCKETS = {"member": "members", "task": "tasks", "card": "cards"}
_Scope = tuple[str, str, str]


def _require_id(name: str, value: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-blank string")


def _scope(host_id: str, session_id: str, project_id: str) -> _Scope:
    _require_id("host_id", host_id)
    _require_id("session_id", session_id)
    _require_id("project_id", project_id)
    return host_id, session_id, project_id


def _check_json_structure(value: Any) -> None:
    # Reject Python containers and object keys that json.dumps silently coerces.
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("Payload object keys must be strings")
            _check_json_structure(item)
    elif isinstance(value, list):
        for item in value:
            _check_json_structure(item)
    elif isinstance(value, tuple):
        raise ValueError("Payload arrays must be lists")


def _payload_json(payload: dict[str, Any]) -> str:
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")
    try:
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
        _check_json_structure(payload)
    except (TypeError, RecursionError) as exc:
        raise ValueError("payload must be a JSON object") from exc
    return encoded


def _ack(status: str, sequence: int | None) -> dict[str, str | int]:
    if sequence is None:
        return {"status": status}
    return {"status": status, "sequence": sequence}


def _event(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "kind": row["kind"],
        "entity_id": row["entity_id"],
        "version": row["version"],
        "payload": json.loads(row["payload"]),
        "sequence": row["sequence"],
    }


def _high_sequence(conn: sqlite3.Connection, scope: _Scope) -> int:
    return conn.execute("""
        SELECT COALESCE(MAX(sequence), 0) FROM contract_review_events
        WHERE host_id = ? AND session_id = ? AND project_id = ?
    """, scope).fetchone()[0]


def init_review_projection_schema(conn: sqlite3.Connection) -> None:
    """Initialize projection tables in the caller's write transaction."""
    # Receipts are immutable. Only accepted receipts have a feed sequence.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS contract_review_events (
            host_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            project_id TEXT NOT NULL,
            event_id TEXT NOT NULL,
            kind TEXT NOT NULL CHECK (kind IN ('member', 'task', 'card')),
            entity_id TEXT NOT NULL,
            version INTEGER NOT NULL,
            payload TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('applied', 'duplicate', 'stale', 'conflict')),
            sequence INTEGER,
            CHECK ((status = 'applied') = (sequence IS NOT NULL)),
            PRIMARY KEY (host_id, session_id, project_id, event_id),
            UNIQUE (host_id, session_id, project_id, sequence)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS contract_review_entities (
            host_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            project_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            sequence INTEGER NOT NULL,
            PRIMARY KEY (host_id, session_id, project_id, kind, entity_id),
            FOREIGN KEY (host_id, session_id, project_id, sequence)
                REFERENCES contract_review_events (host_id, session_id, project_id, sequence)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS contract_review_event_conflicts (
            host_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            project_id TEXT NOT NULL,
            event_id TEXT NOT NULL,
            input_digest TEXT NOT NULL,
            PRIMARY KEY (host_id, session_id, project_id, event_id, input_digest),
            FOREIGN KEY (host_id, session_id, project_id, event_id)
                REFERENCES contract_review_events (host_id, session_id, project_id, event_id)
        )
    """)


def upsert_review_event_in_transaction(
    conn: sqlite3.Connection,
    *,
    host_id: str,
    session_id: str,
    project_id: str,
    event_id: str,
    kind: str,
    entity_id: str,
    version: int,
    payload: dict[str, Any],
) -> dict[str, str | int]:
    """Record one validated event in the caller's write transaction.

    The connection must use sqlite3.Row and have foreign keys enabled.
    """
    scope = _scope(host_id, session_id, project_id)
    _require_id("event_id", event_id)
    _require_id("entity_id", entity_id)
    if not isinstance(kind, str) or kind not in _BUCKETS:
        raise ValueError("kind must be member, task or card")
    if type(version) is not int or not _SQLITE_INT_MIN <= version <= _SQLITE_INT_MAX:
        raise ValueError("version must be a signed 64-bit integer")
    payload_json = _payload_json(payload)
    event_key = (*scope, event_id)
    content = (kind, entity_id, version, payload_json)
    prior = conn.execute("""
        SELECT kind, entity_id, version, payload, status, sequence
        FROM contract_review_events
        WHERE host_id = ? AND session_id = ? AND project_id = ? AND event_id = ?
    """, event_key).fetchone()
    if prior is not None:
        if content == (prior["kind"], prior["entity_id"], prior["version"], prior["payload"]):
            return _ack(prior["status"], prior["sequence"])
        digest_input = json.dumps(content, separators=(",", ":")).encode("ascii")
        conn.execute("""
            INSERT INTO contract_review_event_conflicts (host_id, session_id, project_id, event_id, input_digest)
            VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING
        """, (*event_key, hashlib.sha256(digest_input).hexdigest()))
        return _ack("conflict", None)

    entity_key = (*scope, kind, entity_id)
    current = conn.execute("""
        SELECT e.version, e.payload
        FROM contract_review_entities AS c
        JOIN contract_review_events AS e USING (host_id, session_id, project_id, sequence)
        WHERE c.host_id = ? AND c.session_id = ? AND c.project_id = ? AND c.kind = ? AND c.entity_id = ?
    """, entity_key).fetchone()
    sequence = None
    if current is None or version > current["version"]:
        status = "applied"
        sequence = _high_sequence(conn, scope) + 1
    elif version < current["version"]:
        status = "stale"
    else:
        status = "duplicate" if payload_json == current["payload"] else "conflict"

    conn.execute("""
        INSERT INTO contract_review_events (
            host_id, session_id, project_id, event_id, kind, entity_id, version, payload, status, sequence
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (*event_key, *content, status, sequence))
    if sequence is not None:
        conn.execute("""
            INSERT INTO contract_review_entities (host_id, session_id, project_id, kind, entity_id, sequence)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (host_id, session_id, project_id, kind, entity_id)
            DO UPDATE SET sequence = excluded.sequence
        """, (*entity_key, sequence))
    return _ack(status, sequence)


def _read_snapshot(conn: sqlite3.Connection, scope: _Scope) -> dict[str, Any]:
    high_sequence = _high_sequence(conn, scope)
    rows = conn.execute("""
        SELECT e.kind, e.entity_id, e.version, e.payload, e.sequence
        FROM contract_review_entities AS c
        JOIN contract_review_events AS e USING (host_id, session_id, project_id, sequence)
        WHERE c.host_id = ? AND c.session_id = ? AND c.project_id = ?
        ORDER BY c.sequence
    """, scope).fetchall()
    buckets: dict[str, list[dict[str, Any]]] = {bucket: [] for bucket in _BUCKETS.values()}
    for row in rows:
        buckets[_BUCKETS[row["kind"]]].append(_event(row))
    return {"highSequence": high_sequence, **buckets}


@contextmanager
def _readonly_projection(path: str | Path, *, timeout: float) -> Iterator[sqlite3.Connection]:
    uri = f"{Path(path).absolute().as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=timeout)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        yield conn


def _is_legacy_projection(conn: sqlite3.Connection) -> bool:
    schema = conn.execute("""
        SELECT type, name FROM sqlite_master
        WHERE name IN (
            'contract_review_commands', 'contract_review_events',
            'contract_review_entities', 'contract_review_event_conflicts'
        )
    """).fetchall()
    # The command-store consumer owns the one-time projection backfill.
    return {(row["type"], row["name"]) for row in schema} == {("table", "contract_review_commands")}


def read_review_snapshot_readonly(
    path: str | Path, *, host_id: str, session_id: str, project_id: str,
    event_page: tuple[int, int] | None = None,
) -> dict[str, Any]:
    """Read current state and optionally an (after, limit) sequence page in one snapshot."""
    scope = _scope(host_id, session_id, project_id)
    with _readonly_projection(path, timeout=30.0) as conn:
        legacy = _is_legacy_projection(conn)
        if legacy:
            snapshot = {"highSequence": 0, **{bucket: [] for bucket in _BUCKETS.values()}}
        else:
            snapshot = _read_snapshot(conn, scope)
        if event_page is not None:
            snapshot["eventSequences"] = [] if legacy else [row[0] for row in conn.execute("""
                SELECT sequence FROM contract_review_events
                WHERE host_id = ? AND session_id = ? AND project_id = ? AND sequence > ?
                ORDER BY sequence LIMIT ?
            """, (*scope, *event_page))]
        return snapshot


def read_review_head_readonly(path: str | Path, *, host_id: str, session_id: str, project_id: str) -> int:
    """Probe the scoped head without reading payloads or backfilling the database."""
    scope = _scope(host_id, session_id, project_id)
    with _readonly_projection(path, timeout=0.1) as conn:
        return 0 if _is_legacy_projection(conn) else _high_sequence(conn, scope)


class ContractReviewProjectionStore:
    """Store ordered review state for scopes explicitly resolved by the caller."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._transaction(write=True) as conn:
            init_review_projection_schema(conn)

    @contextmanager
    def _transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=30.0)) as conn, conn:
            conn.row_factory = sqlite3.Row
            if write:
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("PRAGMA synchronous=FULL")
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn

    def upsert_review_event(
        self,
        *,
        host_id: str,
        session_id: str,
        project_id: str,
        event_id: str,
        kind: str,
        entity_id: str,
        version: int,
        payload: dict[str, Any],
    ) -> dict[str, str | int]:
        """Record an outcome and advance the projection only for a newer version.

        Returns:
            The original or new outcome, with a sequence only for applied events.
        """
        with self._transaction(write=True) as conn:
            return upsert_review_event_in_transaction(
                conn,
                host_id=host_id,
                session_id=session_id,
                project_id=project_id,
                event_id=event_id,
                kind=kind,
                entity_id=entity_id,
                version=version,
                payload=payload,
            )

    def read_review_snapshot(self, *, host_id: str, session_id: str, project_id: str) -> dict[str, Any]:
        """Return the current entities and feed high-water mark from one snapshot."""
        scope = _scope(host_id, session_id, project_id)
        with self._transaction() as conn:
            return _read_snapshot(conn, scope)

    def read_review_events(
        self, *, host_id: str, session_id: str, project_id: str, after: int, limit: int,
    ) -> list[dict[str, Any]]:
        """Return up to limit accepted events strictly after the scoped cursor."""
        scope = _scope(host_id, session_id, project_id)
        if type(after) is not int or not 0 <= after <= _SQLITE_INT_MAX:
            raise ValueError("after must be a non-negative signed 64-bit integer")
        if type(limit) is not int or not 1 <= limit <= _MAX_EVENT_LIMIT:
            raise ValueError(f"limit must be an integer from 1 to {_MAX_EVENT_LIMIT}")
        with self._transaction() as conn:
            rows = conn.execute("""
                SELECT kind, entity_id, version, payload, sequence FROM contract_review_events
                WHERE host_id = ? AND session_id = ? AND project_id = ? AND sequence > ?
                ORDER BY sequence LIMIT ?
            """, (*scope, after, limit)).fetchall()
        return [_event(row) for row in rows]
