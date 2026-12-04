"""Resolve native supplement replies against the original confirmed chat."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from .contract_review_commands import NativeSupplementRequest, _record, native_intake_binding, native_roster_text

_REPLY_ID = re.compile(r"supplement-[0-9a-f]{64}")


def resolve_supplement_reply(
    path: Path, *, host_id: str, actor: str, session_id: str, project: str, reply_to: object, submission_key: str,
) -> tuple[dict[str, str | int], bool]:
    """Read the current local card and confirmation; the worker checks live availability."""
    if not isinstance(reply_to, str) or _REPLY_ID.fullmatch(reply_to) is None:
        raise PermissionError("Contract review reply unavailable")
    sidecars = (path.with_name(path.name + suffix) for suffix in ("-journal", "-wal", "-shm"))
    if any(p.is_symlink() for p in (path.parent, path, *sidecars)) or not path.is_file():
        raise PermissionError("Contract review reply unavailable")

    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        row = conn.execute("""
            SELECT e.payload FROM contract_review_entities AS c
            JOIN contract_review_events AS e USING (host_id, session_id, project_id, sequence)
            WHERE c.host_id = ? AND c.session_id = ? AND c.project_id = ?
                AND c.kind = 'card' AND c.entity_id = ?
                AND e.kind = c.kind AND e.entity_id = c.entity_id AND e.status = 'applied'
        """, (host_id, session_id, project, reply_to)).fetchone()
        if row is None:
            raise PermissionError("Contract review reply unavailable")
        payload = json.loads(row["payload"])
        if not isinstance(payload, dict) or payload.get("type") != "supplement-request":
            raise PermissionError("Contract review reply unavailable")
        source_id, run_id, rev = (payload.get(key) for key in ("messageId", "runId", "planRev"))
        supplement = NativeSupplementRequest.parse(payload)
        if (supplement is None or not native_roster_text(source_id) or not native_roster_text(run_id)
                or supplement.entity_id(run_id) != reply_to):
            raise PermissionError("Contract review reply unavailable")

        origin = conn.execute("""
            SELECT c.* FROM contract_review_commands AS c
            JOIN contract_review_confirmation_imports AS i USING (message_id)
            WHERE c.host_id = ? AND c.actor_id = ? AND c.session_id = ? AND c.message_id = ?
                AND i.run_id = ?
        """, (host_id, actor, session_id, source_id, run_id)).fetchone()
        binding = native_intake_binding(_record(origin)) if origin is not None else None
        if binding is None:
            raise PermissionError("Contract review reply unavailable")
        source_project, _, plan_id, min_rev = binding
        if (source_project != project or payload.get("planId") != plan_id
                or type(rev) is not int or not min_rev <= rev <= 2_147_483_647):
            raise PermissionError("Contract review reply unavailable")

        # An accepted command no longer needs staging for replay. submit() still
        # compares the entire immutable input and raises on a conflicting key.
        prior = conn.execute("""
            SELECT 1 FROM contract_review_commands
            WHERE host_id = ? AND actor_id = ? AND session_id = ? AND submission_key = ?
        """, (host_id, actor, session_id, submission_key)).fetchone()
    return {
        "project": project, "replyTo": reply_to, "sourceMessageId": source_id,
        "planId": plan_id, "planRev": rev, "runId": run_id,
        "memberId": supplement.member_id, "attempt": supplement.attempt,
        "requestId": supplement.request_id, "role": supplement.role,
    }, prior is not None
