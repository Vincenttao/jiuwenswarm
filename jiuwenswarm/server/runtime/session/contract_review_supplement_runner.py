"""Replay native supplement commands without changing their expert occurrence."""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
import uuid
from collections.abc import AsyncIterable, AsyncIterator
from contextlib import AsyncExitStack, aclosing
from dataclasses import dataclass
from typing import Any

import httpx

from .contract_review_commands import (
    ContractReviewCommand,
    ContractReviewCommandStore,
    NativeSupplementRequest,
    native_intake_binding,
)
from .contract_review_confirmation import _parse_confirmation, _unique_object
from .contract_review_intake_runner import Authorizer, FileOpener, SourceForbidden, _segment

_DIGEST = re.compile(r"[0-9a-f]{64}")
_REPLY = re.compile(r"supplement-[0-9a-f]{64}")
_RECEIPT_ID = re.compile(r"[A-Za-z0-9_.:@+-]{1,512}")


class _StaleSupplement(ValueError):
    """The persisted supplement no longer has the required source or proof."""


def _identifier(value: object) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= 256 and value.isprintable()
            and value == value.strip() and value not in (".", ".."))


def _header(value: object, limit: int = 256) -> bool:
    return isinstance(value, str) and 0 < len(value) <= limit and all("!" <= c <= "~" for c in value)


@dataclass(frozen=True, slots=True)
class _Supplement:
    project: str
    source_id: str
    plan_id: str
    plan_rev: int
    run_id: str
    request: NativeSupplementRequest
    file_ref: str
    usage: str

    @classmethod
    def parse(cls, command: ContractReviewCommand) -> _Supplement:
        target, message = command.target, command.message
        if not isinstance(target, dict) or not isinstance(message, dict):
            raise _StaleSupplement
        project, source_id, plan_id, run_id = (target.get(k) for k in ("project", "sourceMessageId", "planId", "runId"))
        rev, reply = target.get("planRev"), target.get("replyTo")
        request = NativeSupplementRequest.parse(target)
        if (not all(_identifier(value) for value in (project, source_id, plan_id, run_id, command.message_id))
                or type(rev) is not int or not 1 <= rev <= 2_147_483_647
                or not isinstance(reply, str) or not _REPLY.fullmatch(reply)
                or request is None or not _identifier(request.member_id) or not _header(command.message_id)
                or not _header(request.request_id) or not _header(request.role)):
            raise _StaleSupplement
        files, usage = message.get("files"), message.get("usageDecision")
        if (not isinstance(files, list) or len(files) != 1 or not isinstance(files[0], dict)
                or usage not in ("attachment", "pending")):
            raise _StaleSupplement
        ref = files[0].get("fileRef")
        if (not isinstance(ref, str) or not _DIGEST.fullmatch(ref)
                or files[0].get("filename") != f"review-{ref}.pdf" or files[0].get("role") != request.role):
            raise _StaleSupplement
        return cls(project, source_id, plan_id, rev, run_id, request, ref, usage)


def _response_object(response: httpx.Response) -> dict[str, Any]:
    body = json.loads(response.content, object_pairs_hook=_unique_object)
    if not isinstance(body, dict):
        raise ValueError("Invalid native supplement response")
    return body


def _receipt(response: httpx.Response, usage: str, *, from_lookup: bool = False) -> dict[str, str]:
    body = _response_object(response)
    submission, operation = body.get("submissionId"), body.get("operationKey")
    decision = body.get("usageDecision")
    decided = from_lookup and usage == "pending" and decision in ("attachment", "revision")
    if ((decision != usage and not decided) or {"code", "error"} & body.keys()
            or not isinstance(submission, str) or not _RECEIPT_ID.fullmatch(submission)
            or (operation is None and decision not in ("pending", "revision"))
            or (operation is not None and (not isinstance(operation, str) or not _RECEIPT_ID.fullmatch(operation)))):
        # A malformed success can hide a committed upload. Retry by lookup, never by
        # issuing another upload in this attempt.
        raise ValueError("Invalid native supplement receipt")
    receipt = {"submissionId": submission, "usageDecision": decision}
    if operation is not None and decision != "revision":
        receipt["operationKey"] = operation
    return receipt


async def _multipart(chunks: AsyncIterator[bytes], boundary: str) -> AsyncIterator[bytes]:
    yield (f"--{boundary}\r\n"
           'Content-Disposition: form-data; name="file"; filename="supplement.pdf"\r\n'
           "Content-Type: application/pdf\r\n\r\n").encode("ascii")
    async for chunk in chunks:
        yield chunk
    yield f"\r\n--{boundary}--\r\n".encode("ascii")


class NativeSupplementRunner:
    """Run one host-scoped supplement using the current source and Java proof."""

    def __init__(
        self,
        store: ContractReviewCommandStore,
        client: httpx.AsyncClient,
        authorizer: Authorizer,
        open_file: FileOpener,
        *, hub_only: bool = False,
    ) -> None:
        self._store = store
        self._client = client
        self._authorizer = authorizer
        self._open_file = open_file
        self._hub_only = hub_only

    def _claim(self, host_id: str, now: float, lease_seconds: float) -> ContractReviewCommand | None:
        until = now + lease_seconds
        if not host_id or not math.isfinite(now) or not math.isfinite(until) or until <= now:
            raise ValueError("A host and a finite positive lease are required")
        with self._store._transaction() as conn:
            hub_filter = """AND EXISTS (SELECT 1 FROM contract_review_routes r
                WHERE r.message_id=contract_review_commands.message_id AND r.route='HUB')""" if self._hub_only else ""
            row = conn.execute(f"""
                SELECT sequence FROM contract_review_commands
                WHERE host_id = ? AND branch = 'supplement' AND receipt IS NULL
                    AND (lease_until IS NULL OR lease_until <= ?) {hub_filter}
                ORDER BY sequence LIMIT 1
            """, (host_id, now)).fetchone()
            if row is None:
                return None
            sequence = row["sequence"]
            conn.execute("""
                UPDATE contract_review_commands SET lease_token = ?, lease_until = ? WHERE sequence = ?
            """, (uuid.uuid4().hex, until, sequence))
            return self._store._read_sequence(conn, sequence)

    async def run_once(self, *, now: float | None = None, lease_seconds: float = 60, host_id: str) -> bool:
        """Lease at most one command and report whether its receipt was committed."""
        started = time.monotonic()
        if now is None:
            now = time.time()
        command = await asyncio.to_thread(self._claim, host_id, now, lease_seconds)
        if command is None:
            return False
        remaining = lease_seconds - (time.monotonic() - started)
        if remaining <= 0:
            return False
        try:
            async with asyncio.timeout(remaining):
                receipt = await self._run(command)
        except PermissionError:
            receipt = {"code": "FORBIDDEN"}
        except _StaleSupplement:
            receipt = {"code": "SUPPLEMENT_STALE"}
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status in (401, 403):
                receipt = {"code": "FORBIDDEN"}
            elif status in (404, 409, 410, 412):
                receipt = {"code": "SUPPLEMENT_STALE"}
            elif status in (400, 413, 415, 422):
                receipt = {"code": "UPSTREAM_REJECTED"}
            else:
                # The mutation may have committed before an error or lost reply.
                # Leave the lease intact so the next attempt starts with a lookup.
                raise
        assert command.lease_token is not None

        def complete() -> bool:
            return self._store.complete(
                command.message_id, command.lease_token, receipt, now=now + (time.monotonic() - started),
            )

        return await asyncio.to_thread(complete)

    async def _run_hub(self, command, source, supplement: _Supplement, binding) -> dict[str, str]:
        import os

        from .contract_review_hub_client import ContractReviewHubClient, configured_signing_key
        from .contract_review_hub_snapshot import _parse_hub_snapshot

        if supplement.usage != "attachment":
            raise _StaleSupplement
        hub_url = os.getenv("REVIEW_HUB_URL", "").strip()
        if not hub_url:
            raise httpx.ConnectError("HUB URL is not configured")
        signing_key = configured_signing_key()
        if signing_key is None:
            await self._authorize(command)
        async with ContractReviewHubClient(
            hub_url, token=os.getenv("REVIEW_HUB_TOKEN", ""), command_store_path=self._store.path,
            token_authorizer=self._authorizer if signing_key is not None else None,
        ) as hub:
            proof = _parse_hub_snapshot(await hub.get_task(source), source, binding)
            request = supplement.request
            if proof is None or proof.plan_rev != supplement.plan_rev or proof.run_id != supplement.run_id:
                raise _StaleSupplement
            if not any((item.member_id, item.attempt, item.request_id, item.role)
                       == (request.member_id, request.attempt, request.request_id, request.role)
                       for item in proof.supplement_requests):
                raise _StaleSupplement
            if signing_key is None:
                await self._authorize(command)
            await hub.supplement_review(source, {
                "commandId": command.message_id,
                "input": {
                    "batchId": supplement.run_id, "memberTaskId": request.member_id,
                    "attempt": request.attempt, "requestId": request.request_id,
                    "materialId": supplement.file_ref, "version": 1,
                    "uploadKey": command.message_id,
                    "reason": f"Explicit native supplement usage: {supplement.usage}",
                },
            })
        return {"submissionId": command.message_id, "usageDecision": supplement.usage,
                "operationKey": command.message_id}

    async def _authorize(self, command: ContractReviewCommand) -> str:
        token = await self._authorizer(command)
        if not _header(token, 4096):
            raise SourceForbidden("Missing native supplement scope")
        return token

    async def _request(
        self,
        method: str,
        path: str,
        token: str,
        *,
        params: dict[str, str] | None = None,
        payload: dict[str, str] | None = None,
        upload_headers: dict[str, str] | None = None,
        content: AsyncIterable[bytes] | None = None,
    ) -> httpx.Response:
        base = self._client.base_url
        if base.scheme not in ("http", "https") or not base.host or base.userinfo or base.query or base.fragment:
            raise ValueError("Invalid native review API origin")
        url = base.copy_with(raw_path=base.raw_path.rstrip(b"/") + path.encode("ascii"))
        return await self._client.request(
            method, url, params=params, json=payload, content=content,
            headers={"Authorization": f"Bearer {token}", **(upload_headers or {})},
            auth=None, follow_redirects=False,
        )

    async def _run(self, command: ContractReviewCommand) -> dict[str, str]:
        supplement = _Supplement.parse(command)
        source = await asyncio.to_thread(
            self._store.read_scoped, self._store.path, host_id=command.host_id, actor_id=command.actor_id,
            session_id=command.session_id, message_id=supplement.source_id,
        )
        binding = native_intake_binding(source) if source is not None else None
        if (binding is None or binding[0] != supplement.project or binding[2] != supplement.plan_id
                or binding[3] > supplement.plan_rev):
            raise _StaleSupplement

        ownership = await asyncio.to_thread(self._store.route_of, self._store.path, source.message_id)
        if ownership is not None and ownership[0] == "HUB":
            return await self._run_hub(command, source, supplement, binding)

        token = await self._authorize(command)
        project_path = f"/v1/projects/{_segment(supplement.project)}"
        plan = await self._request("GET", f"{project_path}/plans/{_segment(supplement.plan_id)}", token)
        plan.raise_for_status()
        if plan.status_code != 200:
            raise ValueError("Unexpected native confirmation status")
        proof = _parse_confirmation(_response_object(plan), source, binding)
        request = supplement.request
        if (proof is None or proof.plan_rev != supplement.plan_rev or proof.run_id != supplement.run_id
                or not any(member["memberId"] == request.member_id for member in proof.members)):
            raise _StaleSupplement

        member_path = f"{project_path}/members/{_segment(request.member_id)}/supplements"
        recorded = await self._request(
            "GET", f"{member_path}/receipts/{_segment(command.message_id)}", token,
            params={"attempt": str(request.attempt), "requestId": request.request_id},
        )
        if recorded.status_code != 404:
            recorded.raise_for_status()
            if recorded.status_code != 200:
                raise ValueError("Unexpected native supplement receipt status")
            # The source could have been revoked while the signed reads were in flight.
            await self._authorize(command)
            return _receipt(recorded, supplement.usage, from_lookup=True)
        if request not in proof.supplement_requests:
            raise _StaleSupplement

        # A receipt does not require a still-open request. Either mutation does.
        token = await self._authorize(command)
        ticket = await self._request(
            "POST", f"{project_path}/upload-tickets", token,
            payload={"action": "supplement", "member": request.member_id, "request_id": command.message_id},
        )
        ticket.raise_for_status()
        if ticket.status_code not in (200, 201):
            raise ValueError("Unexpected native supplement ticket status")
        upload_ticket = _response_object(ticket).get("token")
        if not _header(upload_ticket, 4096):
            raise ValueError("Invalid native supplement ticket")

        token = await self._authorize(command)
        boundary = uuid.uuid4().hex
        headers = {
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "X-Upload-Ticket": upload_ticket,
            "Idempotency-Key": command.message_id,
            "X-Expert-Attempt": str(request.attempt),
            "X-Supplement-Request": request.request_id,
            "X-Material-Role": request.role,
            "X-Usage-Decision": supplement.usage,
            "X-Usage-Reason": f"Explicit native supplement usage: {supplement.usage}",
        }
        async with AsyncExitStack() as stack:
            stream = await self._open_file(command, supplement.file_ref)
            close = getattr(stream, "aclose", None)
            if close is not None:
                stack.push_async_callback(close)
            chunks = aiter(stream)
            if chunks is not stream:
                close = getattr(chunks, "aclose", None)
                if close is not None:
                    stack.push_async_callback(close)
            content = await stack.enter_async_context(aclosing(_multipart(chunks, boundary)))
            uploaded = await self._request("POST", member_path, token, upload_headers=headers, content=content)
        uploaded.raise_for_status()
        if uploaded.status_code not in (200, 201, 202):
            raise ValueError("Unexpected native supplement upload status")
        return _receipt(uploaded, supplement.usage)
