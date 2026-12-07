"""Read Java's committed native confirmation without replaying mutations."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

from .contract_review_commands import (
    ContractReviewCommand,
    ContractReviewCommandStore,
    NativeSupplementDecision,
    NativeSupplementRequest,
    native_intake_binding,
    native_roster_text,
)
from .contract_review_intake_runner import Authorizer


@dataclass(frozen=True, slots=True)
class NativeConfirmation:
    run_id: str
    plan_rev: int
    members: list[dict[str, str]]
    reports: dict[int, str]
    supplement_requests: tuple[NativeSupplementRequest, ...] = ()
    supplement_decisions: tuple[NativeSupplementDecision, ...] | None = ()


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate native confirmation field")
    return result


def _is_digest(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(char in "0123456789abcdef" for char in value)


def _parse_report_ref(value: object) -> tuple[int, str] | None:
    if not isinstance(value, dict):
        return None
    revision, digest = value.get("revision"), value.get("digest")
    if type(revision) is not int or not 1 <= revision <= 2_147_483_647 or not _is_digest(digest):
        return None
    return revision, digest


def _parse_supplement_requests(value: object, member_ids: set[str]) -> tuple[NativeSupplementRequest, ...]:
    # An invalid optional list proves no actionable requests, but does not invalidate the roster or reports.
    if not isinstance(value, list):
        return ()
    requests = []
    seen = set()
    for row in value:
        request = NativeSupplementRequest.parse(row)
        if request is None or request.member_id not in member_ids:
            return ()
        key = (request.member_id, request.attempt)
        if key in seen:
            return ()
        seen.add(key)
        requests.append(request)
    return tuple(requests)


def _parse_supplement_decisions(value: object, member_ids: set[str]) -> tuple[NativeSupplementDecision, ...] | None:
    # An empty list allows historical replay; a malformed list cannot prove it.
    if not isinstance(value, list):
        return None
    decisions = []
    seen = set()
    for row in value:
        decision = NativeSupplementDecision.parse(row)
        if decision is None or decision.member_id not in member_ids:
            return None
        key = (decision.member_id, decision.attempt, decision.submission_id)
        if key in seen:
            return None
        seen.add(key)
        decisions.append(decision)
    return tuple(decisions)


def _parse_confirmation(
    plan: object, command: ContractReviewCommand, binding: tuple[str, str, str, int],
) -> NativeConfirmation | None:
    project, intake_id, plan_id, min_rev = binding
    if (not isinstance(plan, dict) or plan.get("planId") != plan_id or plan.get("intakeId") != intake_id
            or plan.get("project") != command.target["project"] or plan.get("projectId", project) != project):
        return None
    rev, run_id, digest = plan.get("rev"), plan.get("runId"), plan.get("digest")
    if (type(rev) is not int or not min_rev <= rev <= 2_147_483_647 or not native_roster_text(run_id)
            or not _is_digest(digest)):
        return None
    source = plan.get("confirmation")
    if not isinstance(source, dict) or (
        source.get("hostInstance"), source.get("sessionId"), source.get("messageId"), source.get("runId"),
    ) != (command.host_id, command.session_id, command.message_id, run_id):
        return None

    members = source.get("members")
    if not isinstance(members, list) or not members:
        return None
    confirmed = []
    seen = set()
    for member in members:
        if not isinstance(member, dict):
            return None
        fields = {key: member.get(key) for key in ("memberId", "specialty", "expert")}
        if not all(native_roster_text(value) for value in fields.values()) or fields["memberId"] in seen:
            return None
        seen.add(fields["memberId"])
        confirmed.append(fields)

    raw_reports = source.get("reports", [])
    if not isinstance(raw_reports, list):
        return None
    reports: dict[int, str] = {}
    for raw in raw_reports:
        ref = _parse_report_ref(raw)
        if ref is None:
            return None
        revision, report_digest = ref
        if reports.setdefault(revision, report_digest) != report_digest:
            return None
    requests = _parse_supplement_requests(source.get("supplementRequests"), seen)
    decisions = _parse_supplement_decisions(source.get("supplementDecisions", []), seen)
    return NativeConfirmation(run_id, rev, confirmed, reports, requests, decisions)


async def recover_native_confirmation(
    store: ContractReviewCommandStore,
    client: httpx.AsyncClient,
    authorizer: Authorizer,
    command: ContractReviewCommand,
) -> None:
    """Recover one receipt in its current tenant only if the remote proof matches."""
    binding = native_intake_binding(command)
    if binding is None:
        return
    project, _, plan_id, _ = binding
    base = client.base_url
    if (project in (".", "..") or plan_id in (".", "..")
            or base.scheme not in ("http", "https") or not base.host
            or base.userinfo or base.query or base.fragment):
        return
    token = await authorizer(command)
    path = f"/v1/projects/{quote(project, safe='')}/plans/{quote(plan_id, safe='')}"
    url = base.copy_with(raw_path=base.raw_path.rstrip(b"/") + path.encode("ascii"))
    response = await client.get(
        url, headers={"Authorization": f"Bearer {token}"}, auth=None, follow_redirects=False, timeout=10,
    )
    if response.status_code in (401, 403, 404):
        return
    response.raise_for_status()
    if response.status_code != 200:
        return
    proof = _parse_confirmation(json.loads(response.content, object_pairs_hook=_unique_object), command, binding)
    if proof is None:
        return

    # Ownership and lifecycle may have changed while the signed GET was in flight.
    from .contract_review_chat_source import with_native_source_lock

    await with_native_source_lock(
        command.actor_id, command.session_id,
        lambda _session, _project: store.import_native_confirmation(
            command, proof.run_id, proof.members, plan_rev=proof.plan_rev, reports=proof.reports,
            supplement_requests=proof.supplement_requests, supplement_decisions=proof.supplement_decisions or (),
        ),
        expected_project=project,
    )
