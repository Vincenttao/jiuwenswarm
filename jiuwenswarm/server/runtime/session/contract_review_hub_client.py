"""Minimal JSON-RPC/A2A client for the contract review Hub.

The business envelope is JSON text in a single A2A text part. Hub task and
context identities are durably bound to the original command before returning.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx

from .contract_review_commands import ContractReviewCommand, ContractReviewCommandStore
from .contract_review_hub_snapshot import _hub_public_plan


class HubRpcError(RuntimeError):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.data = data


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def configured_signing_key() -> bytes | None:
    """Opt in to server-side per-command tokens; never infer a key from a static token."""
    value = os.getenv("REVIEW_HUB_SIGNING_KEY") or os.getenv("REVIEW_WORKBENCH_SIGNING_KEY")
    return value.encode("utf-8") if value else None


class ContractReviewHubClient:
    def __init__(
        self, base_url: str, *, token: str = "", timeout: float = 30.0,
        command_store_path: Path | None = None, transport: httpx.AsyncBaseTransport | None = None,
        token_authorizer: Callable[[ContractReviewCommand], Awaitable[str]] | None = None,
    ) -> None:
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/") + "/", timeout=timeout, transport=transport,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        self._token_authorizer = token_authorizer
        self._command_store_path = command_store_path
        self._sequence = 0

    async def __aenter__(self) -> ContractReviewHubClient:
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _rpc(self, command: ContractReviewCommand, method: str, params: dict[str, Any]) -> Any:
        self._sequence += 1
        rpc_id = f"workswarm-{self._sequence}"
        headers = None
        if self._token_authorizer is not None:
            token = await self._token_authorizer(command)
            headers = {"Authorization": f"Bearer {token}"}
        response = await self._client.post(
            "a2a", json={"jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params},
            headers=headers,
        )
        response.raise_for_status()
        body = response.json()
        if body.get("jsonrpc") != "2.0" or body.get("id") != rpc_id:
            raise HubRpcError(-32603, "Invalid JSON-RPC response identity")
        if "error" in body:
            error = body["error"]
            raise HubRpcError(int(error.get("code", -32603)), str(error.get("message", "Hub RPC failed")), error.get("data"))
        if "result" not in body:
            raise HubRpcError(-32603, "Missing JSON-RPC result")
        return body["result"]

    @staticmethod
    def _binding(command: ContractReviewCommand) -> tuple[str, str]:
        route = command.target["routeEpoch"]
        task_id = route.get("hubTaskId")
        context_id = route.get("hubContextId")
        if not isinstance(task_id, str) or not task_id or not isinstance(context_id, str) or not context_id:
            raise HubRpcError(-32602, "Hub task identity has not been persisted")
        return task_id, context_id

    async def _send(self, command: ContractReviewCommand, business: dict[str, Any], *, create: bool) -> dict[str, Any]:
        route = command.target["routeEpoch"]
        context_id = route.get("hubContextId") or f"contract-review:{route['epoch']}:{command.message_id}"
        message: dict[str, Any] = {
            "messageId": f"a2a-{hashlib.sha256(_canonical(business).encode('utf-8')).hexdigest()[:32]}",
            "contextId": context_id,
            "role": "ROLE_USER",
            "parts": [{"text": _canonical(business)}],
        }
        if not create:
            task_id, context_id = self._binding(command)
            message["taskId"] = task_id
            message["contextId"] = context_id
        result = await self._rpc(command, "SendMessage", {"message": message})
        task = result.get("task") if isinstance(result, dict) else None
        if not isinstance(task, dict) or not isinstance(task.get("metadata", {}).get("snapshot"), dict):
            raise HubRpcError(-32603, "Hub response has no task snapshot")
        task_id = task.get("id")
        response_context = task.get("contextId")
        if not isinstance(task_id, str) or not task_id or response_context != context_id:
            raise HubRpcError(-32603, "Hub response has inconsistent task identity")
        if self._command_store_path is not None:
            ContractReviewCommandStore.bind_hub_task(
                self._command_store_path, command.message_id, task_id=task_id,
                context_id=context_id, route_epoch=int(route["epoch"]),
            )
        return _hub_public_plan(task["metadata"]["snapshot"])

    @staticmethod
    def _create_input(command: ContractReviewCommand) -> dict[str, Any]:
        payload = command.message
        route = command.target["routeEpoch"]
        materials = [
            {"materialId": item["materialId"], "version": item["version"], "role": item["role"]}
            for item in payload["materials"]
        ]
        instruction = payload["instruction"].replace("\r\n", "\n").replace("\r", "\n").strip()
        return {
            "version": 1,
            "action": "create",
            "project": route["projectId"],
            "sessionId": command.session_id,
            "sourceSessionId": command.session_id,
            "messageId": command.message_id,
            "instruction": instruction,
            "contractId": payload["contractId"],
            "bodyVersion": payload["bodyVersion"],
            "materials": materials,
            "digest": payload["digest"],
            "hostInstance": command.host_id,
        }

    async def create_review(self, command: ContractReviewCommand) -> dict[str, Any]:
        return await self._send(command, self._create_input(command), create=True)

    async def revise_plan(self, command: ContractReviewCommand, edit: dict[str, Any]) -> dict[str, Any]:
        route = command.target["routeEpoch"]
        business = {
            "version": 1, "action": "revise", "project": route["projectId"],
            "sourceSessionId": command.session_id,
            "commandId": f"{command.message_id}:revise:{edit['expectedRevision']}:"
                         f"{hashlib.sha256(_canonical(edit).encode('utf-8')).hexdigest()}",
            "planId": edit["planId"], "expectedRevision": edit["expectedRevision"],
            "edit": edit["edit"],
        }
        return await self._send(command, business, create=False)

    async def confirm_plan(self, command: ContractReviewCommand, confirmation: dict[str, Any]) -> dict[str, Any]:
        route = command.target["routeEpoch"]
        business = {
            "version": 1, "action": "confirm", "project": route["projectId"],
            "sourceSessionId": command.session_id,
            "commandId": f"{command.message_id}:confirm:{confirmation['expectedRevision']}",
            "planId": confirmation["planId"], "expectedRevision": confirmation["expectedRevision"],
        }
        snapshot = await self._send(command, business, create=False)
        snapshot["memberIds"] = [
            member["memberTaskId"] for member in snapshot.get("members", [])
            if isinstance(member, dict) and isinstance(member.get("memberTaskId"), str)
        ]
        snapshot["replay"] = False
        return snapshot

    async def supplement_review(self, command: ContractReviewCommand, supplement: dict[str, Any]) -> dict[str, Any]:
        route = command.target["routeEpoch"]
        business = {
            "version": 1, "action": "supplement", "project": route["projectId"],
            "sourceSessionId": command.session_id,
            "commandId": supplement["commandId"], **supplement["input"],
        }
        return await self._send(command, business, create=False)

    async def get_task(self, command: ContractReviewCommand) -> dict[str, Any]:
        task_id, _ = self._binding(command)
        result = await self._rpc(command, "GetTask", {"id": task_id, "sourceSessionId": command.session_id})
        if not isinstance(result, dict) or not isinstance(result.get("metadata", {}).get("snapshot"), dict):
            raise HubRpcError(-32603, "Hub GetTask response has no snapshot")
        return _hub_public_plan(result["metadata"]["snapshot"])
