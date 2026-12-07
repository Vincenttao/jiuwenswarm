"""Authorize native contract-review submissions and stream their session uploads."""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextvars import copy_context
from inspect import isawaitable
import re
import sqlite3
from typing import Any

from agent_gateway.common.protocol_ids import is_valid_session_id
from jiuwenswarm.common import utils
from jiuwenswarm.common.schema.message import ReqMethod
from jiuwenswarm.enterprise.tenant.tenant_context import TenantContext
from jiuwenswarm.server.runtime.attachments import contract_review_upload, upload_storage
from jiuwenswarm.server.runtime.session.contract_review_commands import (
    ContractReviewCommand,
    ContractReviewCommandStore,
)

_MAX_FILES = 8
_MAX_CONTENT = 32_768
_TOKEN = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}")
# Reserve case variants too on case-insensitive filesystems.
_MANAGED_PDF = re.compile(r"review-[0-9a-f]{64}\.pdf", re.ASCII | re.IGNORECASE)
_ROLES = ("contract", "bill-of-quantities", "schedule", "drawing")


def _text(value: Any, limit: int) -> bool:
    if not isinstance(value, str) or not 0 < len(value) <= limit or not value.strip():
        return False
    try:
        return len(value.encode("utf-8")) <= limit
    except UnicodeError:
        return False


def _token(value: Any) -> bool:
    return isinstance(value, str) and _TOKEN.fullmatch(value) is not None


def _session(value: Any) -> bool:
    return (
        isinstance(value, str) and bool(value) and is_valid_session_id(value)
        and upload_storage.safe_session_dirname(value) == value
    )


def _pdf_name(value: Any) -> bool:
    return (
        _text(value, 255) and len(value) > 4 and value.lower().endswith(".pdf")
        and value == value.strip()
        and not any(c in '/\\:<>"|?*' or ord(c) < 32 or ord(c) == 127 for c in value)
        and upload_storage.safe_upload_filename(value, fallback="") == value
    )


def _attachments(value: Any, *, require_contract: bool = True) -> list[dict[str, str]]:
    if not isinstance(value, list) or not 1 <= len(value) <= _MAX_FILES:
        raise ValueError("Invalid contract review attachments")
    files = []
    refs = set()
    names = set()
    for item in value:
        if not isinstance(item, Mapping):
            raise ValueError("Invalid contract review attachment")
        ref, name, role = item.get("fileRef"), item.get("filename"), item.get("role")
        if not _token(ref) or not _pdf_name(name) or role not in _ROLES:
            raise ValueError("Invalid contract review attachment")
        if ref in refs or name.casefold() in names:
            raise ValueError("Duplicate contract review attachment")
        refs.add(ref)
        names.add(name.casefold())
        files.append({"fileRef": ref, "filename": name, "role": role})
    if require_contract and sum(item["role"] == "contract" for item in files) != 1:
        raise ValueError("Exactly one contract PDF is required")
    return files


def _supplement_file(value: Any, role: Any, usage: Any) -> dict[str, str]:
    if usage not in ("attachment", "pending"):
        raise ValueError("Invalid supplement usage decision")
    files = _attachments(value, require_contract=False)
    if (len(files) != 1 or files[0]["role"] != role
            or not contract_review_upload.is_digest_ref(files[0]["fileRef"])):
        raise ValueError("A single managed PDF with the requested role is required")
    return files[0]


def _is_managed_upload(file_ref: str, filename: str) -> bool:
    return contract_review_upload.is_digest_ref(file_ref) or _MANAGED_PDF.fullmatch(filename) is not None


def _require_managed_upload(session_id: str, actor: str, project: Any, file_ref: str, filename: str) -> None:
    if not _text(project, 256) or not contract_review_upload.is_digest_ref(file_ref):
        raise contract_review_upload.UploadNotReady
    contract_review_upload.require_completed_upload(session_id, actor, project, file_ref, filename)


async def admit_native_chat(
    request: Any,
    store: ContractReviewCommandStore,
    host_id: str,
    metadata_resolver: Callable[[str], Mapping[str, Any] | None | Awaitable[Mapping[str, Any] | None]],
) -> ContractReviewCommand | None:
    """Record only an explicit native chat submission from its authorized source."""
    if request.req_method not in (ReqMethod.CHAT_SEND, ReqMethod.CHAT_SEND.value):
        return None
    params = request.params
    if not isinstance(params, Mapping) or "contract_review" not in params:
        return None
    review = params["contract_review"]
    if not isinstance(review, Mapping):
        raise ValueError("Invalid contract review submission")

    actor, session_id = request.user_id, request.session_id
    tenant_user = TenantContext.current_user_id()
    if not _text(actor, 256) or not _session(session_id) or (tenant_user and tenant_user != actor):
        raise PermissionError("Invalid contract review source")
    try:
        metadata = await asyncio.to_thread(metadata_resolver, session_id)
        if isawaitable(metadata):
            metadata = await metadata
    except Exception:
        raise PermissionError("Contract review source unavailable") from None
    if not isinstance(metadata, Mapping) or (
        metadata.get("user_id") != actor
        or metadata.get("session_id", session_id) != session_id
        or metadata.get("archived") or metadata.get("is_archived")
        or metadata.get("archived_at") or metadata.get("status") == "archived"
        or metadata.get("execution_blocked") or metadata.get("metadata_corrupted")
    ):
        raise PermissionError("Contract review source unavailable")
    project = metadata.get("project_id")
    if not _text(project, 256):
        raise PermissionError("Contract review source has no project")

    submission_key, content = review.get("submissionKey"), params.get("query")
    is_reply = "replyTo" in review
    empty_reply = is_reply and isinstance(content, str) and content == ""
    if not _token(submission_key) or not (empty_reply or _text(content, _MAX_CONTENT)):
        raise ValueError("Invalid contract review submission key or content")

    if is_reply:
        from .contract_review_supplement_reply import resolve_supplement_reply

        def submit_reply(source_session: str, source_project: str) -> ContractReviewCommand:
            target, replay = resolve_supplement_reply(
                store.path, host_id=host_id, actor=actor, session_id=source_session, project=source_project,
                reply_to=review["replyTo"], submission_key=submission_key,
            )
            usage = review.get("usageDecision")
            file = _supplement_file(review.get("files"), target["role"], usage)
            if not replay:
                _require_managed_upload(source_session, actor, source_project, file["fileRef"], file["filename"])
            message = {"content": content, "usageDecision": usage, "files": [file]}
            return store.submit(host_id, actor, source_session, submission_key, "supplement", message, target)

        return await with_native_source_lock(actor, session_id, submit_reply, expected_project=project)

    files = _attachments(review.get("files"))
    message = {"content": content, "files": files}
    staged = [item for item in files if _is_managed_upload(item["fileRef"], item["filename"])]

    def submit(source_session: str, source_project: str) -> ContractReviewCommand:
        for item in staged:
            _require_managed_upload(source_session, actor, source_project, item["fileRef"], item["filename"])
        try:
            return store.submit(host_id, actor, source_session, submission_key, "intake", message,
                                {"project": source_project})
        except (OSError, sqlite3.Error):
            raise OSError("Unable to record contract review submission") from None

    if staged:
        return await with_native_source_lock(actor, session_id, submit, expected_project=project)
    return await asyncio.to_thread(submit, session_id, project)


async def resolve_native_source_context(
    actor: str, session_id: str | None, *, expected_project: str | None = None,
) -> str:
    """Resolve the current project of an owned, active session in the bound tenant."""
    return await asyncio.to_thread(_resolve_native_source_context, actor, session_id, expected_project)


def _resolve_native_source_context(actor: str, session_id: str | None, expected_project: str | None) -> str:
    from jiuwenswarm.server.runtime.session import lifecycle, session_metadata
    from jiuwenswarm.server.runtime.session.contract_review_intake_runner import SourceForbidden

    tenant_user = TenantContext.current_user_id()
    if (session_id is None or not _session(session_id) or not _text(actor, 256)
            or (tenant_user and tenant_user != actor)):
        raise SourceForbidden("Invalid contract review source")

    try:
        sessions = utils.get_agent_sessions_dir()
        session = sessions / session_id
        if any(path.is_symlink() for path in (sessions, session, session / "metadata.json")):
            raise SourceForbidden("Invalid contract review source path")
        state = lifecycle.state("session", session_id)
        if (state.get("blocked") or state.get("write_blocked") or state.get("deleted")
                or lifecycle.logically_archived(state) or lifecycle.session_paths(session_id)[1].exists()):
            raise SourceForbidden("Contract review source unavailable")
        metadata = session_metadata.get_session_metadata(session_id, cache_bust=True, enable_writeback=False)
    except SourceForbidden:
        raise
    except lifecycle.LifecycleError as exc:
        if exc.code == "BAD_REQUEST":
            raise SourceForbidden("Invalid contract review source") from None
        raise OSError("Unable to read contract review source") from None
    except (OSError, ValueError):
        raise OSError("Unable to read contract review source") from None
    if not isinstance(metadata, Mapping) or (
        metadata.get("user_id") != actor or metadata.get("session_id", session_id) != session_id
        or metadata.get("archived") or metadata.get("is_archived") or metadata.get("archive_time")
        or metadata.get("archived_at") or metadata.get("status") == "archived"
        or metadata.get("execution_blocked") or metadata.get("metadata_corrupted")
    ):
        raise SourceForbidden("Contract review source unavailable")
    project = metadata.get("project_id")
    if not _text(project, 256) or (expected_project is not None and project != expected_project):
        raise SourceForbidden("Contract review source unavailable")
    return project


async def with_native_source_lock(
    actor: str, session_id: str | None, action: Callable[[str, str], Any], *, expected_project: str | None = None,
) -> Any:
    """Keep the final source check and its disk action in one locked worker thread."""
    from jiuwenswarm.server.runtime.session import lifecycle
    from jiuwenswarm.server.runtime.session.contract_review_intake_runner import SourceForbidden

    if session_id is None:
        raise SourceForbidden("Invalid contract review source")
    project = await resolve_native_source_context(actor, session_id, expected_project=expected_project)

    def locked():
        try:
            with lifecycle.resource_lock("session", session_id):
                _resolve_native_source_context(actor, session_id, project)
                state = lifecycle.state("project", project)
                if (state.get("blocked") or state.get("write_blocked") or state.get("deleted")
                        or lifecycle.logically_archived(state)):
                    raise SourceForbidden("Contract review source unavailable")
                return action(session_id, project)
        except lifecycle.LifecycleError as exc:
            if exc.code == "BAD_REQUEST":
                raise SourceForbidden("Invalid contract review source") from None
            raise OSError("Unable to access contract review source") from None

    return await asyncio.to_thread(locked)


async def recheck_native_source(command: ContractReviewCommand) -> str:
    """Verify the persisted source against current metadata without writing back."""
    from jiuwenswarm.server.runtime.session.contract_review_intake_runner import SourceForbidden

    project = command.target.get("project") if isinstance(command.target, Mapping) else None
    if not _text(project, 256):
        raise SourceForbidden("Invalid contract review source")
    return await resolve_native_source_context(command.actor_id, command.session_id, expected_project=project)


async def authorize_native_intake(command: ContractReviewCommand, signing_key: bytes) -> str:
    """Read the current source identity before minting a short-lived API token."""
    project = await recheck_native_source(command)
    actor = command.actor_id

    def encode(data: bytes) -> bytes:
        return base64.urlsafe_b64encode(data).rstrip(b"=")

    now = int(time.time())
    claims = {"iss": "workswarm-contract-review", "aud": "contract-review", "sub": actor,
              "iat": now, "exp": now + 300, "project": project,
              "sourceSessionId": command.session_id}
    signed = encode(b'{"alg":"HS256","typ":"JWT"}') + b"." + encode(json.dumps(claims).encode())
    return (signed + b"." + encode(hmac.digest(signing_key, signed, "sha256"))).decode("ascii")


async def open_native_upload(command: ContractReviewCommand, file_ref: str) -> AsyncIterator[bytes]:
    """Resolve an opaque ref from the durable message, never from a caller path."""
    session_id = command.session_id
    tenant_user = TenantContext.current_user_id()
    if not _session(session_id) or not _token(file_ref) or (tenant_user and tenant_user != command.actor_id):
        raise PermissionError("Invalid contract review upload reference")
    try:
        message = command.message if isinstance(command.message, Mapping) else {}
        branch = getattr(command, "branch", "intake")
        if branch == "supplement":
            target = command.target if isinstance(command.target, Mapping) else {}
            files = [_supplement_file(message.get("files"), target.get("role"), message.get("usageDecision"))]
        elif branch == "intake":
            files = _attachments(message.get("files"))
        else:
            raise ValueError("Invalid contract review upload branch")
    except ValueError:
        raise PermissionError("Invalid contract review upload reference") from None
    filename = next((item["filename"] for item in files if item["fileRef"] == file_ref), None)
    if filename is None:
        raise PermissionError("Invalid contract review upload reference")

    # Commands recorded before admission checked filenames still need the same binding.
    if _is_managed_upload(file_ref, filename):
        project = command.target.get("project") if isinstance(command.target, Mapping) else None
        await asyncio.to_thread(_require_managed_upload, session_id, command.actor_id, project, file_ref, filename)

    # Pin the trusted tenant context even if iteration happens in another task.
    context = copy_context()

    def read_chunk(offset: int) -> tuple[bytes, int, bool]:
        try:
            from jiuwenswarm.enterprise import is_enterprise

            sessions = utils.get_agent_sessions_dir()
            personal = TenantContext.current_tenant_root() is None and not is_enterprise()
            options = {}
            if personal:
                sessions = sessions.parent.resolve(strict=True) / sessions.name
                options["native_personal"] = True
            path = sessions / session_id / "uploads" / filename
            result = upload_storage.read_session_upload_chunk(
                session_id, str(path), offset, upload_storage.UPLOAD_READ_CHUNK_BYTES, **options,
            )
            data = base64.b64decode(result["data_base64"], validate=True)
        except PermissionError:
            raise PermissionError("Contract review upload unavailable") from None
        except (OSError, ValueError):
            raise OSError("Contract review upload unavailable") from None
        return data, result["size"], result["eof"]

    async def stream() -> AsyncIterator[bytes]:
        offset = 0
        expected_size = None
        while True:
            data, size, eof = await asyncio.to_thread(context.copy().run, read_chunk, offset)
            if offset == 0:
                if not data.startswith(b"%PDF-"):
                    raise ValueError("Contract review upload is not a PDF")
                expected_size = size
            if size != expected_size or not data or eof != (offset + len(data) == size):
                raise OSError("Contract review upload changed during reading")
            offset += len(data)
            yield data
            if eof:
                return

    return stream()
