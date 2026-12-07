"""Run persisted intake commands against the native contract-review API."""

from __future__ import annotations

import asyncio
import math
import time
import uuid
from collections.abc import AsyncIterable, Awaitable, Callable
from typing import Any
from urllib.parse import quote

import httpx

from .contract_review_commands import ContractReviewCommand, ContractReviewCommandStore


Authorizer = Callable[[ContractReviewCommand], Awaitable[str]]
FileOpener = Callable[[ContractReviewCommand, str], Awaitable[AsyncIterable[bytes]]]


class SourceForbidden(PermissionError):
    """The source no longer authorizes the persisted command."""


def _required_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Missing or invalid {field}")
    return value


def _segment(value: str) -> str:
    # URL clients can normalize literal dot segments before sending.
    if value in (".", ".."):
        raise ValueError("Dot segments are not valid native API identifiers")
    return quote(value, safe="")


def _positive_int(value: Any, field: str) -> int:
    if type(value) is not int or value < 1:
        raise ValueError(f"Invalid {field}")
    return value


_TERMINAL_UPSTREAM_STATUSES = {400, 403, 404, 409, 413, 415, 422}
_SAFE_UPSTREAM_CODES = {"FORBIDDEN", "PDF_PAGE_NO_TEXT"}


def _terminal_upstream_receipt(response: httpx.Response) -> dict[str, Any] | None:
    if response.status_code not in _TERMINAL_UPSTREAM_STATUSES:
        return None
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        body = {}
    if body.get("retryable") is True:
        return None

    code = body.get("code")
    if not isinstance(code, str) or code not in _SAFE_UPSTREAM_CODES:
        return {"code": "UPSTREAM_REJECTED"}
    receipt: dict[str, Any] = {"code": code}
    page = body.get("page")
    if code == "PDF_PAGE_NO_TEXT" and type(page) is int and 1 <= page <= 2_147_483_647:
        receipt["page"] = page
    return receipt


class NativeIntakeRunner:
    """Replay one intake using a trusted API client and source-session capabilities."""

    def __init__(
        self,
        store: ContractReviewCommandStore,
        client: httpx.AsyncClient,
        authorizer: Authorizer,
        open_file: FileOpener,
    ) -> None:
        self._store = store
        self._client = client
        self._authorizer = authorizer
        self._open_file = open_file

    async def _request(self, method: str, path: str, token: str, **kwargs: Any) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {token}"}
        if "content" in kwargs:
            headers["Content-Type"] = "application/pdf"
        response = await self._client.request(
            method, path, headers=headers, auth=None, follow_redirects=False, **kwargs,
        )
        response.raise_for_status()
        receipt = response.json()
        if not isinstance(receipt, dict):
            raise ValueError("Native API receipt must be an object")
        return receipt

    def _claim_for_host(self, host_id: str, now: float, lease_seconds: float) -> ContractReviewCommand | None:
        # Use the store's transaction and row decoder so this is the same lease
        # protocol as an unscoped claim, without leasing another host's rows.
        until = now + lease_seconds
        if not math.isfinite(now) or not math.isfinite(until) or until <= now:
            raise ValueError("Lease must expire at a finite time after now")
        with self._store._transaction() as conn:
            row = conn.execute("""
                SELECT sequence FROM contract_review_commands
                WHERE host_id = ? AND branch = 'intake' AND receipt IS NULL
                    AND (lease_until IS NULL OR lease_until <= ?)
                    AND NOT EXISTS (
                        SELECT 1 FROM contract_review_routes AS r
                        WHERE r.message_id = contract_review_commands.message_id AND r.route = 'HUB'
                    )
                ORDER BY sequence LIMIT 1
            """, (host_id, now)).fetchone()
            if row is None:
                return None
            sequence = row["sequence"]
            conn.execute("""
                UPDATE contract_review_commands SET lease_token = ?, lease_until = ?
                WHERE sequence = ?
            """, (uuid.uuid4().hex, until, sequence))
            return self._store._read_sequence(conn, sequence)

    async def run_once(
        self, *, now: float | None = None, lease_seconds: float = 60,
        finish_forbidden: bool = False, host_id: str | None = None,
    ) -> bool:
        """Return whether a receipt was committed; retryable failures keep their lease."""
        started = time.monotonic()
        if now is None:
            now = time.time()
        if host_id is None:
            command = self._store.claim(now=now, lease_seconds=lease_seconds, branch="intake")
        else:
            command = await asyncio.to_thread(self._claim_for_host, host_id, now, lease_seconds)
        if command is None:
            return False
        try:
            token = _required_text(await self._authorizer(command), "source-session signature")
        except SourceForbidden:
            if not finish_forbidden:
                raise
            receipt = {"code": "FORBIDDEN"}
        else:
            try:
                receipt = await self._run_intake(command, token)
            except httpx.HTTPStatusError as exc:
                if host_id is None:
                    raise
                terminal = _terminal_upstream_receipt(exc.response)
                if terminal is None:
                    raise
                receipt = terminal
        assert command.lease_token is not None  # claim always sets the token
        return self._store.complete(
            command.message_id, command.lease_token, receipt,
            now=now + (time.monotonic() - started),
        )

    async def _run_intake(self, command: ContractReviewCommand, token: str) -> dict[str, Any]:
        project = _segment(_required_text(command.target.get("project"), "project"))
        project_path = f"/v1/projects/{project}"
        files = command.message.get("files")
        if not isinstance(files, list):
            raise ValueError("Intake requires a list of files")
        materials: list[tuple[str, str, str]] = []
        refs: set[str] = set()
        for file in files:
            if not isinstance(file, dict):
                raise ValueError("Invalid intake file")
            ref = _required_text(file.get("fileRef"), "file reference")
            role = _required_text(file.get("role"), "file role")
            if ref in refs:
                raise ValueError("Duplicate intake file reference")
            refs.add(ref)
            materials.append((role, ref, _segment(ref)))
        if sum(role == "contract" for role, _, _ in materials) != 1:
            raise ValueError("Intake requires exactly one contract PDF")

        intake = await self._request(
            "POST", f"{project_path}/intakes", token,
            json={
                "hostInstance": command.host_id,
                "sessionId": command.session_id,
                "messageId": command.message_id,
                "instruction": command.message.get("content"),
                "attachments": [{"fileRef": ref, "role": role} for role, ref, _ in materials],
            },
        )
        intake_id = _required_text(intake.get("intakeId"), "intakeId")
        intake_path = f"{project_path}/intakes/{_segment(intake_id)}"
        contract_id = ""
        body_version = ""
        attachments: list[str] = []
        material_ids: set[str] = set()
        # Upload the contract first without changing registration order.
        for role, ref, encoded_ref in sorted(materials, key=lambda material: material[0] != "contract"):
            stream = await self._open_file(command, ref)
            try:
                material = await self._request(
                    "PUT", f"{intake_path}/materials/{encoded_ref}", token,
                    content=stream,
                )
            finally:
                close = getattr(stream, "aclose", None)
                if close is not None:
                    await close()
            if material.get("role") != role:
                raise ValueError("Native API material role does not match the intake file")
            received_contract = _required_text(material.get("contractId"), "contractId")
            material_id = _required_text(material.get("materialId"), "materialId")
            version = _positive_int(material.get("version"), "material version")
            if role == "contract":
                if material_id != received_contract:
                    raise ValueError("Native API body receipt does not identify the contract")
                contract_id = received_contract
                body_version = f"V{version}"
            else:
                if received_contract != contract_id or material_id in material_ids:
                    raise ValueError("Native API attachment receipt does not match the intake")
                attachments.append(f"{material_id}@V{version}")
            material_ids.add(material_id)

        plan = await self._request(
            "POST", f"{project_path}/contracts/{_segment(contract_id)}/plans", token,
            json={"intakeId": intake_id, "bodyVersion": body_version, "attachments": attachments},
        )
        _required_text(plan.get("planId"), "planId")
        _positive_int(plan.get("rev"), "plan revision")
        return plan
