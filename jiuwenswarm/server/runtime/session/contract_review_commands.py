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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from jiuwenswarm.server.runtime.session.contract_review_projection import (
    init_review_projection_schema,
    upsert_review_event_in_transaction,
)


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


def _project_intake_receipt(conn: sqlite3.Connection, row: sqlite3.Row, receipt: dict[str, Any]) -> None:
    if not isinstance(receipt, dict) or "error" in receipt:
        return
    intake_id, plan_id, rev = receipt.get("intakeId"), receipt.get("planId"), receipt.get("rev")
    if type(rev) is not int or rev <= 0:
        return
    target = json.loads(row["target"])
    project_id = target.get("project") if isinstance(target, dict) else None
    host_id, session_id = row["host_id"], row["session_id"]
    if not all(isinstance(value, str) and value.strip()
               for value in (intake_id, plan_id, project_id, host_id, session_id)):
        return

    # Encode route and scope as separate components so delimiters in IDs cannot alias keys.
    event_scope = ("native:intake:complete", host_id, session_id, project_id)
    coordinator_id = "review-coordinator"
    upsert_review_event_in_transaction(
        conn,
        host_id=host_id,
        session_id=session_id,
        project_id=project_id,
        event_id=_json((*event_scope, "member", coordinator_id)),
        kind="member",
        entity_id=coordinator_id,
        version=1,
        payload={"displayName": "Agent-Hub · 会审协调员"},
    )
    # Each intake revision starts a distinct card, not a new version of an older card.
    upsert_review_event_in_transaction(
        conn,
        host_id=host_id,
        session_id=session_id,
        project_id=project_id,
        event_id=_json((*event_scope, "card", intake_id, rev)),
        kind="card",
        entity_id=f"{intake_id}:plan:{rev}",
        version=1,
        payload={"messageId": row["message_id"], "intakeId": intake_id, "planId": plan_id, "rev": rev},
    )


def native_roster_text(value: object) -> bool:
    """Check the string fields shared by the confirmation and public roster."""
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        value.encode("utf-8")
    except UnicodeError:
        return False
    return True


def native_intake_binding(command: ContractReviewCommand) -> tuple[str, str, str, int] | None:
    """Return the project, intake, plan and minimum revision of a ready receipt."""
    receipt = command.receipt
    if command.branch != "intake" or not isinstance(receipt, dict) or {"code", "error"} & receipt.keys():
        return None
    project = command.target.get("project") if isinstance(command.target, dict) else None
    intake, plan, rev = receipt.get("intakeId"), receipt.get("planId"), receipt.get("rev")
    if (not all(native_roster_text(value) for value in (project, intake, plan))
            or type(rev) is not int or not 1 <= rev <= 2_147_483_647):
        return None
    return project, intake, plan, rev


def native_roster_entity_id(run_id: str, member_id: str) -> str:
    """Build a collision-free identifier within either the member or task kind."""
    return _json((run_id, member_id))


def native_report_entity_id(run_id: str, revision: int) -> str:
    """Identify one immutable report revision in the card projection."""
    return f"{run_id}:report:{revision}"


def _native_report_event_id(message_id: str, run_id: str, revision: int) -> str:
    return _json(("native:intake:confirmed", message_id, "card", run_id, revision))


def _native_roster_event_id(message_id: str, kind: str, run_id: str, member_id: str) -> str:
    return _json(("native:intake:confirmed", message_id, kind, run_id, member_id))


def _native_roster_payload(message_id: str, plan_id: str, run_id: str, member: dict[str, str]) -> dict[str, str]:
    return {
        "messageId": message_id, "planId": plan_id, "runId": run_id,
        "memberId": member["memberId"], "specialty": member["specialty"], "expert": member["expert"],
    }


@dataclass(frozen=True, slots=True)
class NativeSupplementRequest:
    """The allowlisted fields of one confirmed member's current request."""

    member_id: str
    attempt: int
    request_id: str
    role: str
    required_roles: tuple[str, ...] = field(default=(), kw_only=True)
    reason: str = field(default="", kw_only=True)

    @classmethod
    def parse(cls, value: object) -> NativeSupplementRequest | None:
        """Validate one request without retaining any other fields."""
        if not isinstance(value, dict):
            return None
        member_id, attempt, request_id, role = (value.get(key) for key in ("memberId", "attempt", "requestId", "role"))
        if not native_roster_text(member_id) or type(attempt) is not int or not 1 <= attempt <= 2_147_483_647:
            return None
        for text in (request_id, role):
            if not isinstance(text, str) or len(text) > 256 or not native_roster_text(text):
                return None
            if len(text.encode("utf-8")) > 256:
                return None
        return cls(member_id, attempt, request_id, role)

    def entity_id(self, run_id: str) -> str:
        """Identify the request independently of its role or plan revision."""
        identity = _json((run_id, self.member_id, self.attempt, self.request_id))
        return "supplement-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()

    def card_payload(self, message_id: str, plan_id: str, plan_rev: int, run_id: str) -> dict[str, str | int]:
        """Build the public card from the request and its scoped plan proof."""
        payload = {
            "type": "supplement-request", "messageId": message_id, "planId": plan_id, "planRev": plan_rev,
            "runId": run_id, "memberId": self.member_id, "attempt": self.attempt,
            "requestId": self.request_id, "role": self.role,
        }
        if self.required_roles:
            payload["requiredMaterialRoles"] = list(self.required_roles)
        if self.reason:
            payload["reason"] = self.reason
        return payload


@dataclass(frozen=True, slots=True)
class NativeSupplementDecision(NativeSupplementRequest):
    """The allowlisted identity of a supplement awaiting its owner's decision."""

    submission_id: str
    material_id: str
    version: int

    @classmethod
    def parse(cls, value: object) -> NativeSupplementDecision | None:
        """Validate one decision without retaining any provider-only fields."""
        request = NativeSupplementRequest.parse(value)
        if request is None or not isinstance(value, dict):
            return None
        submission_id, material_id, version = (value.get(key) for key in ("submissionId", "materialId", "version"))
        if type(version) is not int or not 1 <= version <= 2_147_483_647:
            return None
        for text in (submission_id, material_id):
            if not native_roster_text(text) or len(text.encode("utf-8")) > 256:
                return None
        if any(part in (".", "..") or any(char in part for char in "/\\%")
               for part in (request.member_id, submission_id)):
            return None
        return cls(request.member_id, request.attempt, request.request_id, request.role,
                   submission_id, material_id, version)

    def entity_id(self, run_id: str) -> str:
        """Identify the decision independently of the material and plan revisions."""
        identity = _json((run_id, self.member_id, self.attempt, self.request_id, self.submission_id))
        return "supplement-decision-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()

    def card_payload(self, message_id: str, plan_id: str, plan_rev: int, run_id: str) -> dict[str, str | int]:
        """Build the public decision card for the confirmed intake."""
        payload = NativeSupplementRequest.card_payload(self, message_id, plan_id, plan_rev, run_id)
        payload.update(type="supplement-decision", submissionId=self.submission_id,
                       materialId=self.material_id, version=self.version)
        return payload


class RouteConflict(SubmissionConflict):
    """The original submission key is already owned by the other route."""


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
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_contract_review_completed_intakes
                ON contract_review_commands(host_id, sequence)
                WHERE branch = 'intake' AND receipt IS NOT NULL
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS contract_review_confirmation_imports (
                    message_id TEXT PRIMARY KEY NOT NULL REFERENCES contract_review_commands(message_id),
                    run_id TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS contract_review_routes (
                    message_id TEXT PRIMARY KEY NOT NULL REFERENCES contract_review_commands(message_id),
                    route TEXT NOT NULL CHECK (route IN ('HUB', 'LEGACY')),
                    route_epoch INTEGER NOT NULL CHECK (route_epoch >= 0)
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_contract_review_hub_pending
                ON contract_review_routes(route, route_epoch, message_id)
            """)
            init_review_projection_schema(conn)
            self._backfill_intake_receipt_projections(conn)

    def read_recovery_page(
        self, host_id: str, *, after: int, through: int | None,
    ) -> tuple[list[tuple[int, ContractReviewCommand]], int]:
        """Page completed intakes, including imported ones, through this sweep's fixed ceiling."""
        uri = self.path.absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            if through is None:
                through = conn.execute("""
                    SELECT COALESCE(MAX(sequence), 0) FROM contract_review_commands
                    WHERE host_id = ? AND branch = 'intake' AND receipt IS NOT NULL
                """, (host_id,)).fetchone()[0]
            rows = conn.execute("""
                SELECT * FROM contract_review_commands
                WHERE host_id = ? AND branch = 'intake' AND receipt IS NOT NULL
                    AND NOT EXISTS (
                        SELECT 1 FROM contract_review_routes AS r
                        WHERE r.message_id = contract_review_commands.message_id AND r.route = 'HUB'
                    )
                    AND sequence > ? AND sequence <= ?
                ORDER BY sequence LIMIT 16
            """, (host_id, after, through)).fetchall()
            return [(row["sequence"], _record(row)) for row in rows], through

    def import_native_confirmation(
        self,
        command: ContractReviewCommand,
        run_id: str,
        members: list[dict[str, str]],
        *,
        plan_rev: int | None = None,
        reports: dict[int, str] | None = None,
        supplement_requests: tuple[NativeSupplementRequest, ...] = (),
        supplement_decisions: tuple[NativeSupplementDecision, ...] = (),
    ) -> bool:
        """Project verified confirmation facts; return whether the roster was newly imported."""
        binding = native_intake_binding(command)
        if binding is None or not members:
            raise ValueError("Missing native confirmation binding or roster")
        project, _, plan_id, min_rev = binding
        supplements = (*supplement_requests, *supplement_decisions)
        if (reports or supplements) and (type(plan_rev) is not int or not min_rev <= plan_rev <= 2_147_483_647):
            raise ValueError("Missing confirmed plan revision for native cards")
        message_id = command.message_id
        with self._transaction() as conn:
            row = conn.execute("""
                SELECT * FROM contract_review_commands WHERE message_id = ?
            """, (message_id,)).fetchone()
            if row is None or _record(row) != command:
                return False
            imported = conn.execute("""
                SELECT run_id FROM contract_review_confirmation_imports WHERE message_id = ?
            """, (message_id,)).fetchone()
            if imported is None:
                self._import_native_roster(conn, command, project, plan_id, run_id, members)
            elif imported["run_id"] != run_id:
                return False

            for revision, digest in (reports or {}).items():
                # The key and version do not depend on the digest. A divergent replay
                # is a conflict, not a new event or an update to the immutable card.
                upsert_review_event_in_transaction(
                    conn, host_id=command.host_id, session_id=command.session_id, project_id=project,
                    event_id=_native_report_event_id(message_id, run_id, revision),
                    kind="card", entity_id=native_report_entity_id(run_id, revision), version=1,
                    payload={
                        "type": "report", "messageId": message_id, "planId": plan_id, "planRev": plan_rev,
                        "runId": run_id, "revision": revision, "digest": digest,
                    },
                )
            if supplements:
                roster = {member["memberId"]: member for member in members}
                scope = (command.host_id, command.session_id, project)
                for supplement in supplements:
                    member = roster.get(supplement.member_id)
                    if member is None or conn.execute("""
                        SELECT 1 FROM contract_review_events
                        WHERE host_id = ? AND session_id = ? AND project_id = ? AND event_id = ?
                            AND kind = 'member' AND status IN ('applied', 'duplicate') AND payload = ?
                    """, (
                        *scope, _native_roster_event_id(message_id, "member", run_id, supplement.member_id),
                        _json(_native_roster_payload(message_id, plan_id, run_id, member)),
                    )).fetchone() is None:
                        continue
                    entity_id = supplement.entity_id(run_id)
                    upsert_review_event_in_transaction(
                        conn, host_id=command.host_id, session_id=command.session_id, project_id=project,
                        event_id=_json(("native:intake:confirmed", message_id, "card", entity_id)),
                        kind="card", entity_id=entity_id, version=1,
                        payload=supplement.card_payload(message_id, plan_id, plan_rev, run_id),
                    )
            return imported is None

    @staticmethod
    def _import_native_roster(
        conn: sqlite3.Connection,
        command: ContractReviewCommand,
        project: str,
        plan_id: str,
        run_id: str,
        members: list[dict[str, str]],
    ) -> None:
        message_id = command.message_id
        for member in members:
            member_id = member["memberId"]
            payload = _native_roster_payload(message_id, plan_id, run_id, member)
            for kind in ("member", "task"):
                event_payload = payload if kind == "member" else {**payload, "state": "PENDING_DISPATCH"}
                result = upsert_review_event_in_transaction(
                    conn, host_id=command.host_id, session_id=command.session_id, project_id=project,
                    event_id=_native_roster_event_id(message_id, kind, run_id, member_id),
                    kind=kind, entity_id=native_roster_entity_id(run_id, member_id),
                    version=1, payload=event_payload,
                )
                if result["status"] not in ("applied", "duplicate"):
                    raise ValueError("Native confirmation conflicts with the current projection")
        conn.execute("""
            INSERT INTO contract_review_confirmation_imports (message_id, run_id) VALUES (?, ?)
        """, (message_id, run_id))

    @staticmethod
    def read_imported_runs(path: Path, *, host_id: str, actor_id: str, session_id: str) -> dict[str, str]:
        """Read immutable confirmation provenance without initializing an older database."""
        sidecars = (path.with_name(path.name + suffix) for suffix in ("-journal", "-wal", "-shm"))
        if any(candidate.is_symlink() for candidate in (path, *sidecars)) or not path.is_file():
            return {}
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as conn, conn:
            conn.execute("BEGIN")
            if conn.execute("""
                SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'contract_review_confirmation_imports'
            """).fetchone() is None:
                return {}
            return dict(conn.execute("""
                SELECT i.message_id, i.run_id FROM contract_review_commands AS c
                JOIN contract_review_confirmation_imports AS i USING (message_id)
                WHERE c.host_id = ? AND c.actor_id = ? AND c.session_id = ?
            """, (host_id, actor_id, session_id)))

    @staticmethod
    def has_native_report_card(
        path: Path, command: ContractReviewCommand, run_id: str, *, plan_rev: int, revision: int, digest: str,
    ) -> bool:
        """Check the current projected card against its durable native import without writing."""
        binding = native_intake_binding(command)
        sidecars = (path.with_name(path.name + suffix) for suffix in ("-journal", "-wal", "-shm"))
        if (binding is None or any(p.is_symlink() for p in (path.parent, path, *sidecars))
                or not path.is_file()):
            return False
        project, _, plan_id, _ = binding
        payload = _json({
            "type": "report", "messageId": command.message_id, "planId": plan_id, "planRev": plan_rev,
            "runId": run_id, "revision": revision, "digest": digest,
        })
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as conn, conn:
            conn.execute("BEGIN")
            if conn.execute("""
                SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'contract_review_confirmation_imports'
            """).fetchone() is None:
                return False
            # The current card must still be version 1, and recovery must have
            # recorded this exact card, not just imported the run's roster.
            return conn.execute("""
                SELECT 1 FROM contract_review_entities AS c
                JOIN contract_review_events AS e USING (host_id, session_id, project_id, sequence)
                JOIN contract_review_events AS n USING (host_id, session_id, project_id)
                JOIN contract_review_confirmation_imports AS i ON i.message_id = ? AND i.run_id = ?
                WHERE c.host_id = ? AND c.session_id = ? AND c.project_id = ?
                    AND c.kind = 'card' AND c.entity_id = ?
                    AND e.kind = c.kind AND e.entity_id = c.entity_id AND e.version = 1 AND e.payload = ?
                    AND n.event_id = ? AND n.status IN ('applied', 'duplicate')
                    AND (n.kind, n.entity_id, n.version, n.payload) = (e.kind, e.entity_id, e.version, e.payload)
            """, (
                command.message_id, run_id, command.host_id, command.session_id, project,
                native_report_entity_id(run_id, revision), payload,
                _native_report_event_id(command.message_id, run_id, revision),
            )).fetchone() is not None

    @staticmethod
    def read_native_supplement_decision(
        path: Path, command: ContractReviewCommand, card_id: str,
    ) -> tuple[NativeSupplementDecision, str, int, dict[str, str]] | None:
        """Resolve an exact persisted decision and its original roster entry without writing."""
        binding = native_intake_binding(command)
        sidecars = (path.with_name(path.name + suffix) for suffix in ("-journal", "-wal", "-shm"))
        if (binding is None or any(p.is_symlink() for p in (path.parent, path, *sidecars))
                or not path.is_file()):
            return None
        project, _, plan_id, min_rev = binding
        scope = (command.host_id, command.session_id, project)
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as conn, conn:
            conn.execute("BEGIN")
            if conn.execute("""
                SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'contract_review_confirmation_imports'
            """).fetchone() is None:
                return None
            imported = conn.execute("""
                SELECT run_id FROM contract_review_confirmation_imports WHERE message_id = ?
            """, (command.message_id,)).fetchone()
            if imported is None:
                return None
            run_id = imported[0]
            row = conn.execute("""
                SELECT e.payload FROM contract_review_entities AS c
                JOIN contract_review_events AS e USING (host_id, session_id, project_id, sequence)
                WHERE c.host_id = ? AND c.session_id = ? AND c.project_id = ?
                    AND c.kind = 'card' AND c.entity_id = ?
                    AND e.kind = c.kind AND e.entity_id = c.entity_id AND e.status = 'applied' AND e.version = 1
            """, (*scope, card_id)).fetchone()
            if row is None:
                return None
            payload = json.loads(row[0])
            decision = NativeSupplementDecision.parse(payload)
            if decision is None:
                return None
            plan_rev = payload.get("planRev")
            if (type(plan_rev) is not int or not min_rev <= plan_rev <= 2_147_483_647
                    or card_id != decision.entity_id(run_id)
                    or payload != decision.card_payload(command.message_id, plan_id, plan_rev, run_id)):
                return None

            member = conn.execute("""
                SELECT payload FROM contract_review_events
                WHERE host_id = ? AND session_id = ? AND project_id = ? AND event_id = ?
                    AND kind = 'member' AND status IN ('applied', 'duplicate')
            """, (*scope, _native_roster_event_id(command.message_id, "member", run_id, decision.member_id))).fetchone()
            if member is None:
                return None
            payload = json.loads(member[0])
            roster_entry = {key: payload.get(key) for key in ("memberId", "specialty", "expert")}
            if (roster_entry["memberId"] != decision.member_id or not all(map(native_roster_text, roster_entry.values()))
                    or payload != _native_roster_payload(command.message_id, plan_id, run_id, roster_entry)):
                return None
            return decision, run_id, plan_rev, roster_entry

    @staticmethod
    def _backfill_intake_receipt_projections(conn: sqlite3.Connection) -> None:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS contract_review_command_migrations (
                name TEXT PRIMARY KEY NOT NULL
            )
        """)
        migration = ("intake_receipt_projection_v1",)
        if conn.execute("""
            SELECT 1 FROM contract_review_command_migrations WHERE name = ?
        """, migration).fetchone() is not None:
            return

        rows = conn.execute("""
            SELECT message_id, host_id, session_id, target, receipt
            FROM contract_review_commands
            WHERE branch = 'intake' AND receipt IS NOT NULL
            ORDER BY sequence
        """)
        for row in rows:
            _project_intake_receipt(conn, row, json.loads(row["receipt"]))

        # Commit the marker together with the projections so a failed backfill can retry.
        conn.execute("""
            INSERT INTO contract_review_command_migrations (name) VALUES (?)
        """, migration)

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
            conn.execute("PRAGMA foreign_keys=ON")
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
        with self._transaction() as conn:
            return self._submit_in_transaction(
                conn, host_id, actor_id, session_id, submission_key, branch, message, target,
                route="LEGACY", route_epoch=0,
            )

    def _submit_in_transaction(
        self,
        conn: sqlite3.Connection,
        host_id: str,
        actor_id: str,
        session_id: str,
        submission_key: str,
        branch: str,
        message: dict[str, Any],
        target: dict[str, Any],
        *,
        route: str,
        route_epoch: int,
    ) -> ContractReviewCommand:
        """Submit and fix route ownership in the caller's immediate transaction."""
        scope = (host_id, actor_id, session_id, submission_key)
        if not all(isinstance(value, str) and value for value in scope):
            raise ValueError("Host, actor, session and submission key are required")
        if route not in ("HUB", "LEGACY") or type(route_epoch) is not int or route_epoch < 0:
            raise ValueError("Invalid contract review route")
        message_json, target_json = _json(message), _json(target)
        immutable = (branch, message_json, target_json)
        row = conn.execute("""
            SELECT * FROM contract_review_commands
            WHERE host_id = ? AND actor_id = ? AND session_id = ? AND submission_key = ?
        """, scope).fetchone()
        if row is not None:
            owned = conn.execute(
                "SELECT route FROM contract_review_routes WHERE message_id = ?", (row["message_id"],),
            ).fetchone()
            old_route = owned["route"] if owned is not None else "LEGACY"
            if old_route != route:
                raise RouteConflict("Submission key belongs to a different review route")
            if immutable != (row["branch"], row["message"], row["target"]):
                raise SubmissionConflict("Submission key already binds different input")
            return _record(row)
        if branch not in ("intake", "supplement"):
            raise ValueError("Unsupported contract review branch")
        digest = hashlib.sha256(_json(immutable).encode("utf-8")).hexdigest()
        message_id = uuid.uuid4().hex
        cursor = conn.execute("""
            INSERT INTO contract_review_commands (
                message_id, host_id, actor_id, session_id, submission_key,
                branch, message, target, input_digest
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (message_id, *scope, *immutable, digest))
        conn.execute(
            "INSERT INTO contract_review_routes (message_id, route, route_epoch) VALUES (?, ?, ?)",
            (message_id, route, route_epoch),
        )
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
                    AND NOT EXISTS (
                        SELECT 1 FROM contract_review_routes AS r
                        WHERE r.message_id = contract_review_commands.message_id AND r.route = 'HUB'
                    )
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

    def claim_hub(
        self, host_id: str, *, now: float, lease_seconds: float = 60,
    ) -> ContractReviewCommand | None:
        """Lease HUB work from every epoch, independently of the current configuration."""
        until = now + lease_seconds
        if not host_id or not math.isfinite(now) or not math.isfinite(until) or until <= now:
            raise ValueError("A host and a finite positive lease are required")
        with self._transaction() as conn:
            row = conn.execute("""
                SELECT c.sequence FROM contract_review_commands AS c
                JOIN contract_review_routes AS r ON r.message_id = c.message_id
                WHERE c.host_id = ? AND c.branch = 'intake' AND c.receipt IS NULL
                    AND r.route = 'HUB' AND (c.lease_until IS NULL OR c.lease_until <= ?)
                ORDER BY c.sequence LIMIT 1
            """, (host_id, now)).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE contract_review_commands SET lease_token = ?, lease_until = ? WHERE sequence = ?",
                (uuid.uuid4().hex, until, row["sequence"]),
            )
            return self._read_sequence(conn, row["sequence"])

    def read_hub_completed(self, host_id: str, *, limit: int = 16) -> list[ContractReviewCommand]:
        """Read completed HUB intakes for idempotent projection recovery."""
        with self._transaction() as conn:
            rows = conn.execute("""
                SELECT c.* FROM contract_review_commands AS c
                JOIN contract_review_routes AS r ON r.message_id = c.message_id
                WHERE c.host_id = ? AND c.branch = 'intake' AND c.receipt IS NOT NULL AND r.route = 'HUB'
                ORDER BY c.sequence LIMIT ?
            """, (host_id, limit)).fetchall()
            return [_record(row) for row in rows]

    @staticmethod
    def route_of(path: Path, message_id: str) -> tuple[str, int] | None:
        """Return immutable ownership without creating a queue during a read."""
        if not path.is_file():
            return None
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as conn:
            row = conn.execute(
                "SELECT route, route_epoch FROM contract_review_routes WHERE message_id = ?", (message_id,),
            ).fetchone()
            if row is None:
                return ("LEGACY", 0)
            return str(row[0]), int(row[1])

    @classmethod
    def bind_hub_task(
        cls, path: Path, message_id: str, *, task_id: str, context_id: str, route_epoch: int,
    ) -> None:
        """Persist Hub identities without changing the immutable intake input."""
        with cls(path)._transaction() as conn:
            row = conn.execute(
                "SELECT c.target, r.route, r.route_epoch FROM contract_review_commands c "
                "JOIN contract_review_routes r USING(message_id) WHERE c.message_id = ?", (message_id,),
            ).fetchone()
            if row is None or row["route"] != "HUB" or int(row["route_epoch"]) != route_epoch:
                raise RouteConflict("Cannot bind a task to a different route or epoch")
            target = json.loads(row["target"])
            route = target["routeEpoch"]
            existing = (route.get("hubTaskId"), route.get("hubContextId"))
            if existing not in ((None, None), (task_id, context_id)):
                raise RouteConflict("Hub task identity conflicts with the durable binding")
            route["hubTaskId"] = task_id
            route["hubContextId"] = context_id
            conn.execute(
                "UPDATE contract_review_commands SET target = ? WHERE message_id = ?",
                (json.dumps(target, ensure_ascii=False, sort_keys=True), message_id),
            )

    def release(self, message_id: str, lease_token: str, *, now: float) -> bool:
        """Return a leased command to pending without manufacturing a receipt."""
        if not math.isfinite(now):
            raise ValueError("Release time must be finite")
        with self._transaction() as conn:
            cursor = conn.execute(
                "UPDATE contract_review_commands SET lease_token = NULL, lease_until = NULL "
                "WHERE message_id = ? AND receipt IS NULL AND lease_token = ? AND lease_until > ?",
                (message_id, lease_token, now),
            )
            return cursor.rowcount == 1

    def complete(
        self, message_id: str, lease_token: str, receipt: dict[str, Any], *, now: float,
    ) -> bool:
        """Acknowledge the current claimant and project eligible intake receipts atomically."""
        if not math.isfinite(now):
            raise ValueError("Completion time must be finite")
        with self._transaction() as conn:
            cursor = conn.execute("""
                UPDATE contract_review_commands
                SET receipt = ?, lease_token = NULL, lease_until = NULL
                WHERE message_id = ? AND receipt IS NULL AND lease_token = ? AND lease_until > ?
            """, (_json(receipt), message_id, lease_token, now))
            if cursor.rowcount != 1:
                return False
            row = conn.execute("""
                SELECT message_id, host_id, session_id, target FROM contract_review_commands
                WHERE message_id = ? AND branch = 'intake'
            """, (message_id,)).fetchone()
            if row is not None:
                _project_intake_receipt(conn, row, receipt)
            return True
