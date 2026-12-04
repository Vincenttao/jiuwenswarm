"""Read Java's committed native confirmation without replaying mutations."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

import httpx

from .contract_review_chat_source import with_native_source_lock
from .contract_review_commands import ContractReviewCommand, ContractReviewCommandStore, native_intake_binding, native_roster_text
from .contract_review_intake_runner import Authorizer


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate native confirmation field")
    return result


def _parse_confirmation(
    plan: object, command: ContractReviewCommand, binding: tuple[str, str, str, int],
) -> tuple[str, list[dict[str, str]]] | None:
    project, intake_id, plan_id, min_rev = binding
    # The signed GET binds the project; any explicit project field must agree.
    if (not isinstance(plan, dict) or plan.get("planId") != plan_id or plan.get("intakeId") != intake_id
            or plan.get("project", project) != project or plan.get("projectId", project) != project):
        return None
    rev, run_id, digest = plan.get("rev"), plan.get("runId"), plan.get("digest")
    if (type(rev) is not int or not min_rev <= rev <= 2_147_483_647 or not native_roster_text(run_id)
            or not isinstance(digest, str) or len(digest) != 64
            or any(char not in "0123456789abcdef" for char in digest)):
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
    return run_id, confirmed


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
    run_id, members = proof

    # Ownership and lifecycle may have changed while the signed GET was in flight.
    await with_native_source_lock(
        command.actor_id, command.session_id,
        lambda _session, _project: store.import_native_confirmation(command, run_id, members),
        expected_project=project,
    )
