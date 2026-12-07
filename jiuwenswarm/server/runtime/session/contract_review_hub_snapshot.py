"""Strict projection of the Java Hub task snapshot into native confirmation facts."""

from __future__ import annotations

from typing import Any

from .contract_review_commands import (
    ContractReviewCommand,
    NativeSupplementRequest,
    native_intake_binding,
    native_roster_text,
)
from .contract_review_confirmation import NativeConfirmation, _is_digest


def _positive_int(value: object) -> bool:
    return type(value) is int and 1 <= value <= 2_147_483_647


def _text(value: object, maximum: int = 512) -> bool:
    return native_roster_text(value) and len(value) <= maximum and len(value.encode("utf-8")) <= maximum * 4


def _hub_public_plan(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Expose compatibility names while retaining the complete Hub v1 snapshot.

    Existing host HTTP handlers consume ``rev`` and ``digest``. They are explicit
    aliases of plan revision/digest, never aliases of the original input digest.
    """
    plan = dict(snapshot)
    if _positive_int(snapshot.get("revision")):
        plan["rev"] = snapshot["revision"]
    if _is_digest(snapshot.get("planDigest")):
        plan["digest"] = snapshot["planDigest"]
    if _text(snapshot.get("batchId")):
        plan["runId"] = snapshot["batchId"]
        members = snapshot.get("members")
        if isinstance(members, list):
            reports = []
            if _positive_int(snapshot.get("reportRevision")) and _is_digest(snapshot.get("reportDigest")):
                reports.append({"revision": snapshot["reportRevision"], "digest": snapshot["reportDigest"]})
            requests = []
            for request in snapshot.get("pendingRequests", []):
                if isinstance(request, dict) and isinstance(request.get("requiredMaterialRoles"), list) \
                        and request["requiredMaterialRoles"]:
                    requests.append({
                        "memberId": request.get("memberTaskId"), "attempt": request.get("attempt"),
                        "requestId": request.get("requestId"), "role": request["requiredMaterialRoles"][0],
                    })
            plan["confirmation"] = {
                "hostInstance": snapshot.get("hostInstance"), "sessionId": snapshot.get("sourceSessionId"),
                "messageId": snapshot.get("messageId"), "runId": snapshot["batchId"],
                "members": [
                    {"memberId": member.get("memberTaskId"), "specialty": member.get("specialty"),
                     "expert": member.get("expertId")}
                    for member in members if isinstance(member, dict)
                ],
                "reports": reports, "supplementRequests": requests, "supplementDecisions": [],
            }
    return plan


def _parse_hub_snapshot(
    snapshot: object, command: ContractReviewCommand, binding: tuple[str, str, str, int] | None = None,
) -> NativeConfirmation | None:
    """Validate every identity used by recovery; malformed snapshots import nothing."""
    binding = binding or native_intake_binding(command)
    if binding is None or not isinstance(snapshot, dict):
        return None
    project, intake_id, plan_id, min_rev = binding
    route = command.target.get("routeEpoch") if isinstance(command.target, dict) else None
    if not isinstance(route, dict):
        return None
    revision = snapshot.get("revision")
    batch_id = snapshot.get("batchId")
    expected_identity = (
        snapshot.get("version") == 1,
        snapshot.get("taskId") == route.get("hubTaskId"),
        snapshot.get("contextId") == route.get("hubContextId"),
        snapshot.get("project") == project == route.get("projectId"),
        snapshot.get("intakeId") == intake_id,
        snapshot.get("planId") == plan_id,
        snapshot.get("hostInstance") == command.host_id,
        snapshot.get("sessionId") == command.session_id,
        snapshot.get("sourceSessionId") == command.session_id,
        snapshot.get("messageId") == command.message_id,
        _positive_int(snapshot.get("snapshotRevision")),
        _positive_int(revision) and revision >= min_rev,
        _text(batch_id, 128),
        snapshot.get("state") in {
            "TASK_STATE_WORKING", "TASK_STATE_INPUT_REQUIRED", "TASK_STATE_COMPLETED",
            "TASK_STATE_FAILED", "TASK_STATE_CANCELED", "TASK_STATE_REJECTED",
        },
        _is_digest(snapshot.get("inputDigest")) and snapshot.get("inputDigest") == command.message.get("digest"),
        _is_digest(snapshot.get("planDigest")),
        snapshot.get("planDigest") == snapshot.get("digest"),
    )
    if not all(expected_identity):
        return None
    key = snapshot.get("delegationKey")
    if (not isinstance(key, dict) or key.get("project") != project
            or key.get("sourceSessionId") != command.session_id
            or key.get("sessionId") != command.session_id or key.get("messageId") != command.message_id):
        return None

    raw_members = snapshot.get("members")
    if not isinstance(raw_members, list) or not raw_members:
        return None
    members: list[dict[str, str]] = []
    member_attempts: dict[str, int] = {}
    for raw in raw_members:
        if not isinstance(raw, dict):
            return None
        member_id, specialty, expert = (raw.get(name) for name in ("memberTaskId", "specialty", "expertId"))
        attempt = raw.get("attempt")
        if (not all(_text(value, 256) for value in (member_id, specialty, expert))
                or member_id in member_attempts or not _positive_int(attempt)
                or not _text(raw.get("state"), 64)):
            return None
        member_attempts[member_id] = attempt
        members.append({"memberId": member_id, "specialty": specialty, "expert": expert})

    raw_requests = snapshot.get("pendingRequests")
    if not isinstance(raw_requests, list):
        return None
    requests: list[NativeSupplementRequest] = []
    seen_requests: set[tuple[str, int, str]] = set()
    for raw in raw_requests:
        if not isinstance(raw, dict) or raw.get("batchId") != batch_id:
            return None
        member_id, attempt, request_id = raw.get("memberTaskId"), raw.get("attempt"), raw.get("requestId")
        roles, reason = raw.get("requiredMaterialRoles"), raw.get("reason")
        if (member_attempts.get(member_id) != attempt or not _text(request_id, 256)
                or not isinstance(roles, list) or not roles
                or any(not _text(role, 256) for role in roles) or len(set(roles)) != len(roles)
                or not _text(reason, 4096)):
            return None
        identity = (member_id, attempt, request_id)
        if identity in seen_requests:
            return None
        seen_requests.add(identity)
        # One public card retains all required roles and the original reason.
        requests.append(NativeSupplementRequest(
            member_id, attempt, request_id, roles[0], required_roles=tuple(roles), reason=reason,
        ))

    raw_opinions = snapshot.get("opinions")
    if not isinstance(raw_opinions, list):
        return None
    for opinion in raw_opinions:
        if (not isinstance(opinion, dict) or member_attempts.get(opinion.get("memberTaskId")) != opinion.get("attempt")
                or not _positive_int(opinion.get("revision")) or not _is_digest(opinion.get("digest"))
                or not isinstance(opinion.get("content"), dict)):
            return None

    report_revision, report_digest = snapshot.get("reportRevision"), snapshot.get("reportDigest")
    reports: dict[int, str] = {}
    if report_revision is not None or report_digest is not None:
        if not _positive_int(report_revision) or not _is_digest(report_digest):
            return None
        reports[report_revision] = report_digest
        if snapshot.get("state") != "TASK_STATE_COMPLETED":
            return None
    return NativeConfirmation(batch_id, revision, members, reports, tuple(requests), ())
