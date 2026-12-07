"""HTTP adapter for durable conversational review routing."""

from __future__ import annotations

import os
import re
from typing import Any

from jiuwenswarm.common import utils
from jiuwenswarm.common.i18n import t
from jiuwenswarm.common.schema.agent import AgentResponse, AgentResponseChunk
from jiuwenswarm.common.schema.message import ReqMethod
from jiuwenswarm.server.context import RequestContext

from .contract_review_commands import RouteConflict, SubmissionConflict
from .contract_review_conversation import ConversationClassifier, ConversationIntakeService
from .contract_review_conversation_store import ConversationIntakeStore

_UPLOAD_HINTS = re.compile(r"\n*【上传文档[\s\S]*$")


def configured_route() -> str | None:
    route = os.getenv("REVIEW_ORCHESTRATION_MODE", "").strip().upper()
    return route if route in ("HUB", "LEGACY") else None


def _original_text(params: dict[str, Any]) -> str:
    content = params.get("content")
    return _UPLOAD_HINTS.sub("", content).strip() if isinstance(content, str) else ""


def _materials(params: dict[str, Any]) -> list[dict[str, Any]]:
    raw: list[Any] = []
    files = params.get("files")
    if isinstance(files, list):
        raw.extend(files)
    elif isinstance(files, dict):
        for group in files.values():
            if isinstance(group, list):
                raw.extend(group)
    media = params.get("media_items")
    if isinstance(media, list):
        raw.extend(media)
    materials = []
    seen = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        content_id = next((item[key] for key in ("contentId", "fileRef", "sha256", "path", "id")
                           if isinstance(item.get(key), str) and item[key].strip()), "")
        if not content_id:
            continue
        role = item.get("role") if isinstance(item.get("role"), str) and item["role"].strip() else "reference"
        version = item.get("version", 1)
        if isinstance(version, str) and version.isdigit():
            version = int(version)
        if type(version) is not int or version < 1:
            version = 1
        identity = (content_id, role, version)
        if identity in seen:
            continue
        seen.add(identity)
        materials.append({"contentId": content_id, "role": role, "version": version})
    return materials


def _language(ctx: RequestContext) -> str:
    params = ctx.request.params if isinstance(ctx.request.params, dict) else {}
    language = params.get("language") or params.get("preferred_language")
    return language if language in ("zh", "en") else "zh"


async def _reply(ctx: RequestContext, content: str, **extra: Any) -> None:
    request = ctx.request
    payload = {"event_type": "chat.final", "content": content, **extra}
    if request.is_stream:
        await ctx.sink.send_chunk(AgentResponseChunk(
            request_id=request.request_id, channel_id=request.channel_id,
            payload={"event_type": "chat.delta", "content": content, **extra},
            metadata=request.metadata, is_complete=False,
        ), sequence=0)
        await ctx.sink.send_chunk(AgentResponseChunk(
            request_id=request.request_id, channel_id=request.channel_id,
            payload=payload, metadata=request.metadata, is_complete=True,
        ), sequence=1)
        return
    await ctx.sink.send_response(AgentResponse(
        request_id=request.request_id, channel_id=request.channel_id,
        ok=True, payload=payload, metadata=request.metadata,
    ))


async def route_http_conversation(ctx: RequestContext) -> bool:
    """Return True only after a durable replay, clarification, or delegation response."""
    request = ctx.request
    route = configured_route()
    host_id = os.getenv("REVIEW_NATIVE_HOST_ID", "").strip()
    params = request.params if isinstance(request.params, dict) else {}
    if (route is None or not host_id or request.req_method != ReqMethod.CHAT_SEND
            or "contract_review" in params or params.get("mode") not in (None, "", "agent")
            or params.get("source") or not request.session_id):
        return False
    content = _original_text(params)
    materials = _materials(params)
    if not content and not materials:
        return False

    from jiuwenswarm.server.agent_http_routes import _request_principal
    from jiuwenswarm.server.runtime.session.session_metadata import get_session_metadata

    principal = _request_principal(ctx.source, request)
    if principal is None:
        return False
    actor, _session = principal
    metadata = get_session_metadata(request.session_id, cache_bust=True, enable_writeback=False)
    if not isinstance(metadata, dict) or metadata.get("user_id") != actor:
        return False
    project = params.get("project") or params.get("project_id") or metadata.get("project_id") or "__unscoped__"
    try:
        model = ctx.services.resolve_model(None)
    except Exception:
        model = None
    store = ConversationIntakeStore(utils.get_agent_sessions_dir().parent / "contract_review_commands.sqlite")
    service = ConversationIntakeService(store, ConversationClassifier(model), route)
    try:
        decision = await service.admit(
            host_id=host_id, actor_id=actor, session_id=request.session_id,
            project_id=str(project), message_id=request.request_id,
            content=content, materials=materials,
        )
    except (RouteConflict, SubmissionConflict) as exc:
        await _reply(ctx, t("contract_review.route_conflict", language=_language(ctx)),
                     code="ROUTE_CONFLICT", error=str(exc))
        return True
    except ValueError as exc:
        await _reply(ctx, t("contract_review.intake_rejected", language=_language(ctx)),
                     code="INVALID_REQUEST", error=str(exc))
        return True
    if decision.kind == "ASK":
        return False
    if decision.kind == "CLARIFY":
        output = decision.structured_output or {}
        question = output.get("question")
        await _reply(ctx, question if isinstance(question, str) else t(
            "contract_review.clarify", language=_language(ctx),
        ), conversationRoute="CLARIFY", originalMessageId=request.request_id)
        return True
    assert decision.delegation is not None
    command = decision.delegation.command
    await _reply(
        ctx, t("contract_review.accepted", language=_language(ctx)),
        conversationRoute="DELEGATE", messageId=command.message_id,
        originalMessageId=request.request_id, route=decision.delegation.route,
        routeEpoch=decision.delegation.route_epoch, status="accepted",
        replay=decision.delegation.replay,
    )
    return True
