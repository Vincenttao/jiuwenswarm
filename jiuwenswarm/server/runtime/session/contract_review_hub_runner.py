"""Recoverable HUB intake and confirmation projection using original commands."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from .contract_review_commands import ContractReviewCommand, ContractReviewCommandStore, native_intake_binding
from .contract_review_hub_client import ContractReviewHubClient
from .contract_review_hub_snapshot import _parse_hub_snapshot


SourceCheck = Callable[[ContractReviewCommand], Awaitable[None]]


def _task_result(result: dict[str, Any]) -> dict[str, Any]:
    task = result.get("task")
    return task if isinstance(task, dict) else result


def _matches_source(result: dict[str, Any], command: ContractReviewCommand) -> bool:
    expected = {
        "hostInstance": command.host_id,
        "sessionId": command.session_id,
        "messageId": command.message_id,
    }
    return all(result.get(key) == value for key, value in expected.items())


class ContractReviewHubRunner:
    def __init__(
        self,
        store: ContractReviewCommandStore,
        client: ContractReviewHubClient,
        source_check: SourceCheck,
    ) -> None:
        self.store = store
        self.client = client
        self.source_check = source_check

    async def run_once(self, host_id: str, *, now: float | None = None) -> bool:
        started = time.monotonic()
        now = time.time() if now is None else now
        command = await asyncio.to_thread(self.store.claim_hub, host_id, now=now)
        if command is None:
            return False
        await self.source_check(command)
        try:
            result = await self.client.create_review(command)
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError):
            # Java GetTask accepts only taskId. Leave this pending and retry create
            # with the original K/digest on a later poll; never mark it completed.
            await asyncio.to_thread(
                self.store.release, command.message_id, command.lease_token, now=time.time(),
            )
            return False
        receipt = _task_result(result)
        if not _matches_source(receipt, command):
            raise ValueError("Hub task source does not match the original command")
        await self.source_check(command)
        assert command.lease_token is not None
        return await asyncio.to_thread(
            self.store.complete, command.message_id, command.lease_token, receipt,
            now=now + (time.monotonic() - started),
        )

    async def recover_projection(self, host_id: str) -> int:
        imported = 0
        commands = await asyncio.to_thread(self.store.read_hub_completed, host_id)
        for command in commands:
            binding = native_intake_binding(command)
            if binding is None:
                continue
            await self.source_check(command)
            result = _task_result(await self.client.get_task(command))
            if not _matches_source(result, command):
                continue
            proof = _parse_hub_snapshot(result, command, binding)
            if proof is None:
                continue
            await self.source_check(command)
            if await asyncio.to_thread(
                self.store.import_native_confirmation, command, proof.run_id, proof.members,
                plan_rev=proof.plan_rev, reports=proof.reports,
                supplement_requests=proof.supplement_requests,
                supplement_decisions=proof.supplement_decisions or (),
            ):
                imported += 1
        return imported
