"""The host restores review cards and tasks from one ordered, durable snapshot."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
from threading import Barrier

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
