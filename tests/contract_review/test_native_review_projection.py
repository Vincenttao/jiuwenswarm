"""The host restores review cards and tasks from one ordered, durable snapshot."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier

import pytest

from jiuwenswarm.server.runtime.session.contract_review_projection import ContractReviewProjectionStore


def test_snapshot_replays_acknowledged_events_without_duplicate_cards_or_state_regression():
    with tempfile.TemporaryDirectory() as directory:
        database = Path(directory) / "contract_review_projection.sqlite"
        scope = {"host_id": "desktop", "session_id": "original", "project_id": "bridge"}
        store = ContractReviewProjectionStore(database)
        coordinator = {"kind": "member", "entity_id": "review-coordinator", "version": 1,
                       "payload": {"displayName": "Agent-Hub · 会审协调员"}}
        first = store.upsert_review_event(**scope, event_id="role", **coordinator)
        assert first == {"status": "applied", "sequence": 1}

        # The sender loses the first acknowledgement. A fresh instance replays the same key.
        store = ContractReviewProjectionStore(database)
        assert store.upsert_review_event(**scope, event_id="role", **coordinator) == first
        plan = {"kind": "card", "entity_id": "intake-a:plan:2", "version": 2,
                "payload": {"intakeId": "intake-a", "planId": "p1", "rev": 2}}
        assert store.upsert_review_event(**scope, event_id="plan-a", **plan)["sequence"] == 2
        checkpoint = store.read_review_snapshot(**scope)
        assert checkpoint["highSequence"] == 2
        assert checkpoint["members"] == [dict(coordinator, sequence=1)]
        assert checkpoint["cards"] == [dict(plan, sequence=2)]
        assert checkpoint["tasks"] == []

        # A commit after the snapshot must be recoverable via the snapshot cursor.
        edited = dict(plan, version=3, payload=dict(plan["payload"], runId="run-a"))
        assert store.upsert_review_event(**scope, event_id="confirmed-a", **edited)["sequence"] == 3
        assert store.upsert_review_event(**scope, event_id="late-a", **plan)["status"] == "stale"
        divergent = dict(edited, payload=dict(edited["payload"], runId="wrong"))
        assert store.upsert_review_event(**scope, event_id="conflicting-a", **divergent)["status"] == "conflict"
        assert store.upsert_review_event(**scope, event_id="confirmed-a", **divergent)["status"] == "conflict"
        assert store.upsert_review_event(**scope, event_id="retry-from-source", **edited)["status"] == "duplicate"
        assert store.read_review_events(**scope, after=checkpoint["highSequence"], limit=10) == [
            dict(edited, sequence=3),
        ]
        reopened = ContractReviewProjectionStore(database).read_review_snapshot(**scope)
        assert reopened["highSequence"] == 3
        assert reopened["cards"] == [dict(edited, sequence=3)]
        assert store.read_review_snapshot(**dict(scope, session_id="another"))["highSequence"] == 0
        assert store.read_review_snapshot(**dict(scope, project_id="tunnel"))["cards"] == []


def test_same_specialty_in_two_batches_gets_distinct_tasks_and_contiguous_events():
    with tempfile.TemporaryDirectory() as directory:
        database = Path(directory) / "contract_review_projection.sqlite"
        scope = {"host_id": "desktop", "session_id": "original", "project_id": "bridge"}
        store = ContractReviewProjectionStore(database)
        begin = Barrier(2)

        def project(run_id):
            begin.wait(timeout=5)
            return store.upsert_review_event(
                **scope, event_id=f"{run_id}:confirmed", kind="task", entity_id=f"{run_id}:legal",
                version=1, payload={"runId": run_id, "memberId": "legal", "status": "pending_dispatch"},
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(project, ("run-a", "run-b")))
        assert sorted(item["sequence"] for item in results) == [1, 2]
        snapshot = store.read_review_snapshot(**scope)
        assert snapshot["highSequence"] == 2
        assert {task["entity_id"] for task in snapshot["tasks"]} == {"run-a:legal", "run-b:legal"}
        assert [event["sequence"] for event in store.read_review_events(**scope, after=0, limit=1)] == [1]
        assert [event["sequence"] for event in store.read_review_events(**scope, after=1, limit=1)] == [2]


def test_completing_intakes_records_one_coordinator_and_two_plan_references_atomically():
    from jiuwenswarm.server.runtime.session.contract_review_commands import ContractReviewCommandStore

    with tempfile.TemporaryDirectory() as directory:
        database = Path(directory) / "contract_review_commands.sqlite"
        scope = {"host_id": "desktop", "session_id": "original", "project_id": "bridge"}
        commands = ContractReviewCommandStore(database)
        projection = ContractReviewProjectionStore(database)
        submission = {"content": "核对付款", "files": []}
        records = [commands.submit("desktop", "alice", "original", key, "intake", submission, {"project": "bridge"})
                   for key in ("first", "second")]
        for index, record in enumerate(records, start=1):
            leased = commands.claim(now=2 * index, lease_seconds=2)
            assert leased.message_id == record.message_id
            receipt = {"intakeId": f"intake-{index}", "planId": f"plan-{index}", "rev": 1,
                       "digest": "a" * 64, "candidates": [{"detail": "require fresh Java authorization"}]}
            assert not commands.complete(record.message_id, "old-lease", receipt, now=2 * index + 1)
            if index == 1:
                with sqlite3.connect(database) as connection:
                    connection.execute("""
                        CREATE TRIGGER simulate_projection_failure BEFORE INSERT ON contract_review_events
                        WHEN new.kind = 'card' BEGIN SELECT RAISE(ABORT, 'projection failed'); END
                    """)
                with pytest.raises(sqlite3.IntegrityError, match="projection failed"):
                    commands.complete(record.message_id, leased.lease_token, receipt, now=2 * index + 1)
                unchanged = commands.read_scoped(database, host_id="desktop", actor_id="alice",
                                                 session_id="original", message_id=record.message_id)
                assert unchanged.receipt is None
                assert unchanged.lease_token == leased.lease_token
                assert projection.read_review_snapshot(**scope)["highSequence"] == 0
                with sqlite3.connect(database) as connection:
                    connection.execute("DROP TRIGGER simulate_projection_failure")
            assert commands.complete(record.message_id, leased.lease_token, receipt, now=2 * index + 1)
            assert not commands.complete(record.message_id, leased.lease_token, receipt, now=2 * index + 1)
        snapshot = ContractReviewProjectionStore(database).read_review_snapshot(**scope)
        assert snapshot["highSequence"] == 3
        assert [item["entity_id"] for item in snapshot["members"]] == ["review-coordinator"]
        assert snapshot["members"][0]["payload"]["displayName"] == "Agent-Hub · 会审协调员"
        assert [item["payload"] for item in snapshot["cards"]] == [
            {"messageId": record.message_id, "intakeId": f"intake-{index}", "planId": f"plan-{index}", "rev": 1}
            for index, record in enumerate(records, start=1)
        ]
        assert snapshot["tasks"] == []


def test_upgrade_recovers_plan_references_from_receipts_created_before_projection():
    from contextlib import closing
    import json

    from jiuwenswarm.server.runtime.session.contract_review_commands import ContractReviewCommandStore

    with tempfile.TemporaryDirectory() as directory:
        database = Path(directory) / "contract_review_commands.sqlite"
        scope = {"host_id": "desktop", "session_id": "original", "project_id": "bridge"}
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute("""
                CREATE TABLE contract_review_commands (
                    sequence INTEGER PRIMARY KEY, message_id TEXT NOT NULL UNIQUE, host_id TEXT NOT NULL,
                    actor_id TEXT NOT NULL, session_id TEXT NOT NULL, submission_key TEXT NOT NULL,
                    branch TEXT NOT NULL, message TEXT NOT NULL, target TEXT NOT NULL, input_digest TEXT NOT NULL,
                    lease_token TEXT, lease_until REAL, receipt TEXT,
                    UNIQUE (host_id, actor_id, session_id, submission_key)
                )
            """)
            connection.execute("""
                INSERT INTO contract_review_commands (
                    message_id, host_id, actor_id, session_id, submission_key, branch,
                    message, target, input_digest, receipt
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, ("a" * 32, "desktop", "alice", "original", "legacy-send", "intake", "{}",
                  '{"project":"bridge"}', "legacy-digest",
                  json.dumps({"intakeId": "old-intake", "planId": "old-plan", "rev": 1})))
        ContractReviewCommandStore(database)
        projection = ContractReviewProjectionStore(database)
        snapshot = projection.read_review_snapshot(**scope)
        assert snapshot["highSequence"] == 2
        assert [item["payload"]["messageId"] for item in snapshot["cards"]] == ["a" * 32]
        assert [item["entity_id"] for item in snapshot["members"]] == ["review-coordinator"]
        ContractReviewCommandStore(database)
        assert projection.read_review_snapshot(**scope) == snapshot


def test_confirmation_import_never_commits_a_partial_roster_or_marker():
    from jiuwenswarm.server.runtime.session.contract_review_commands import ContractReviewCommandStore

    with tempfile.TemporaryDirectory() as directory:
        database = Path(directory) / "contract_review_commands.sqlite"
        scope = {"host_id": "desktop", "session_id": "original", "project_id": "bridge"}
        commands = ContractReviewCommandStore(database)
        projection = ContractReviewProjectionStore(database)
        command = commands.submit("desktop", "alice", "original", "first", "intake",
                                  {"content": "核对付款", "files": []}, {"project": "bridge"})
        claim = commands.claim(now=2, lease_seconds=5)
        draft = {"planId": "plan-1", "intakeId": "intake-1", "rev": 1, "digest": "a" * 64}
        assert commands.complete(command.message_id, claim.lease_token, draft, now=3)
        record = commands.read_scoped(database, host_id="desktop", actor_id="alice",
                                      session_id="original", message_id=command.message_id)
        members = [{"memberId": "legal-1", "specialty": "legal", "expert": "legal-v1"},
                   {"memberId": "finance-1", "specialty": "finance", "expert": "finance-v1"}]
        initial = projection.read_review_snapshot(**scope)
        with sqlite3.connect(database) as connection:
            connection.execute("""
                CREATE TRIGGER fail_second_task BEFORE INSERT ON contract_review_events
                WHEN new.kind = 'task' AND instr(new.payload, 'finance-1') > 0
                BEGIN SELECT RAISE(ABORT, 'second task failed'); END
            """)
        with pytest.raises(sqlite3.IntegrityError, match="second task failed"):
            commands.import_native_confirmation(record, "run-1", members)
        assert projection.read_review_snapshot(**scope) == initial
        assert commands.read_imported_runs(database, host_id="desktop", actor_id="alice", session_id="original") == {}
        with sqlite3.connect(database) as connection:
            connection.execute("DROP TRIGGER fail_second_task")
        assert commands.import_native_confirmation(record, "run-1", members)
        applied = projection.read_review_snapshot(**scope)
        assert applied["highSequence"] == initial["highSequence"] + 4
        assert len(applied["members"]) == 3
        assert len(applied["tasks"]) == 2
        assert not commands.import_native_confirmation(record, "run-1", members)
        assert projection.read_review_snapshot(**scope) == applied
