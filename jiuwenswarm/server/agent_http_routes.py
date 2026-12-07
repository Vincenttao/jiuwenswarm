# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""HTTP 路由。每条路径直接调用一个处理函数，不查 WebSocket 的消息流水线。

和 dev-stable 一样：路径表里的动作各有自己的网址，例如新建对话是
``POST /sessions``。没有专用网址的方法不在这里接收。
原先的列 Agent 和 ``/chat`` 仍保留。
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import uuid
from typing import Any
from urllib.parse import parse_qs

from agent_gateway.common.ws_limits import AGENT_WS_MAX_MESSAGE_BYTES
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from jiuwenswarm.common.log_context import (
    bind_log_session,
    current_log_session_id,
    unbind_log_session,
)
from jiuwenswarm.common.request_ext import METADATA_KEY
from jiuwenswarm.common.schema.agent import AgentRequest
from jiuwenswarm.common.schema.message import ReqMethod
from jiuwenswarm.server import http_chat
from jiuwenswarm.server.app_services import AppServices
from jiuwenswarm.server.context import AgentServerServices, RequestContext
from jiuwenswarm.server.handlers import agents as agent_handlers
from jiuwenswarm.server.http_invoke import invoke_stream, invoke_unary
from jiuwenswarm.server.transports.http_sink import SSESink, UnaryHTTPSink

logger = logging.getLogger(__name__)

HTTP_CONNECTION_ID = "http"
API_PREFIX = "/api/v1"


class _RequestBodyTooLarge(Exception):
    """请求体超过和 WebSocket 相同的单条上限。"""


class RequestBodyLimitMiddleware:
    """请求体超过 WebSocket 单条上限时直接拒绝，避免整段读进内存。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        declared = _content_length(scope)
        if declared is not None and declared > AGENT_WS_MAX_MESSAGE_BYTES:
            await _payload_too_large()(scope, receive, send)
            return
        try:
            body = await _read_bounded_body(receive)
        except _RequestBodyTooLarge:
            await _payload_too_large()(scope, receive, send)
            return
        if body is None:
            return
        await self.app(scope, _replay_body(body, receive), send)


class SessionLogMiddleware:
    """每条网页请求进来时，把日志绑到这次的会话上，离开时解开。

    不用 ``BaseHTTPMiddleware``：它会把流式响应当成客户端已断开并取消任务，
    ``chat/completions`` 和 ``events/stream`` 会在发出内容前结束。
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        session_id = _session_id_from_scope(scope)
        token, previous_trace = bind_log_session(session_id)
        method = scope.get("method", "")
        path = scope.get("path", "")
        logger.info(
            "[AgentHTTPServer] request arrived: method=%s path=%s session_id=%s",
            method,
            path,
            current_log_session_id(),
        )
        try:
            await self.app(scope, receive, send)
        finally:
            unbind_log_session(token, previous_trace)


def _exclude_health_telemetry(scope: Scope) -> bool:
    """Keep health probes out of native FastAPI telemetry, including failures."""
    return (
        scope.get("type") == "http"
        and scope.get("method") == "GET"
        and scope.get("path") == f"{API_PREFIX}/health"
    )


def build_http_app(app_services: AppServices) -> FastAPI:
    """造出 HTTP 应用。业务函数通过工具箱拿服务，不接触 WebSocket 服务器。"""
    from jiuwenswarm.server.runtime.session.contract_review_consumer import native_review_lifespan

    app = FastAPI(
        title="JiuwenSwarm HTTP",
        lifespan=native_review_lifespan,
        docs_url=None,
        redoc_url=None,
        # Older FastAPI versions accept this extra argument without native telemetry.
        telemetry={"exclude": _exclude_health_telemetry},
    )
    app.add_middleware(SessionLogMiddleware)
    # 后加的包在最外层，先拦超大请求体，再记日志。
    app.add_middleware(RequestBodyLimitMiddleware)

    @app.get(f"{API_PREFIX}/health")
    async def health() -> JSONResponse:
        return JSONResponse({"ok": True})

    @app.post(f"{API_PREFIX}/agents/list")
    async def agents_list(request: Request) -> JSONResponse:
        ctx = await _context_from_body(
            app_services,
            request,
            req_method=ReqMethod.AGENTS_LIST,
            sink=UnaryHTTPSink(),
        )
        await invoke_unary(ctx, agent_handlers.handle_agents_list)
        return JSONResponse(ctx.sink.body or {}, status_code=ctx.sink.status_code)

    @app.post(f"{API_PREFIX}/chat")
    async def chat(request: Request):
        body = await _read_json(request)
        params = body.get("params")
        if "contract_review" in body or (isinstance(params, dict) and "contract_review" in params):
            return JSONResponse({
                "ok": False,
                "payload": {"code": "FORBIDDEN", "message": "Untrusted contract review source"},
            }, status_code=403)
        is_stream = bool(body.get("is_stream"))
        if is_stream:
            sink = SSESink()
            ctx = _context_from_mapping(
                app_services,
                body,
                req_method=_chat_method(body),
                sink=sink,
                is_stream=True,
            )

            async def _frames():
                task = asyncio.create_task(invoke_stream(ctx, http_chat.handle_http_chat))
                try:
                    async for frame in sink.frames():
                        yield frame
                finally:
                    await _stop_background_chat(task)

            return StreamingResponse(_frames(), media_type="text/event-stream")

        sink = UnaryHTTPSink()
        ctx = _context_from_mapping(
            app_services,
            body,
            req_method=_chat_method(body),
            sink=sink,
            is_stream=False,
        )
        await invoke_unary(ctx, http_chat.handle_http_chat)
        return JSONResponse(ctx.sink.body or {}, status_code=ctx.sink.status_code)

    @app.post(f"{API_PREFIX}/chat/completions")
    async def chat_completions(request: Request):
        return await _runtime_chat(app_services, request, ReqMethod.CHAT_SEND)

    @app.post(f"{API_PREFIX}/contract-review/uploads")
    async def contract_review_upload(request: Request) -> JSONResponse:
        import os

        from jiuwenswarm.enterprise.tenant.tenant_identity import bind_control_tenant
        from jiuwenswarm.server.runtime.session.contract_review_chat_source import with_native_source_lock
        from jiuwenswarm.server.runtime.attachments.contract_review_upload import UploadChunk, UploadConflict, stage_chunk

        agent_request = _context_from_runtime(
            app_services, request, {}, req_method=ReqMethod.CHAT_SEND,
            sink=UnaryHTTPSink(), is_stream=False,
        ).request
        if not _trusted_contract_review_source(request, agent_request):
            return _native_review_response(agent_request, _NATIVE_REVIEW_FORBIDDEN, 403)
        if not os.environ.get("REVIEW_NATIVE_HOST_ID", "").strip():
            return _native_review_response(agent_request, {"code": "CONTRACT_REVIEW_DISABLED"}, 503)

        try:
            chunk = UploadChunk.from_json(await request.body())
            actor = agent_request.user_id
            with bind_control_tenant(agent_request):
                ack = await with_native_source_lock(
                    actor, agent_request.session_id,
                    lambda session, project: stage_chunk(session, actor, project, chunk),
                )
        except (PermissionError, FileNotFoundError):
            return _native_review_response(agent_request, {"code": "NOT_FOUND"}, 404)
        except UploadConflict:
            return _native_review_response(agent_request, {"code": "UPLOAD_CONFLICT"}, 409)
        except (ValueError, RecursionError):
            return _native_review_response(agent_request, {"code": "INVALID_REQUEST"}, 400)
        except OSError:
            return _native_review_response(agent_request, _NATIVE_REVIEW_UNAVAILABLE, 503)
        return _native_review_response(agent_request, ack)

    @app.get(f"{API_PREFIX}/contract-review/commands/{{message_id}}")
    async def contract_review_command(request: Request, message_id: str) -> JSONResponse:
        ctx = _context_from_runtime(
            app_services, request, {}, req_method=ReqMethod.CHAT_SEND,
            sink=UnaryHTTPSink(), is_stream=False,
        )
        return await _runtime_contract_review_receipt(request, ctx.request, message_id)

    @app.get(f"{API_PREFIX}/contract-review/commands/{{message_id}}/plan")
    @app.patch(f"{API_PREFIX}/contract-review/commands/{{message_id}}/plan")
    @app.post(f"{API_PREFIX}/contract-review/commands/{{message_id}}/plan")
    async def contract_review_plan(request: Request, message_id: str) -> JSONResponse:
        ctx = _context_from_runtime(
            app_services, request, {}, req_method=ReqMethod.CHAT_SEND,
            sink=UnaryHTTPSink(), is_stream=False,
        )
        return await _runtime_contract_review_plan(request, ctx.request, message_id)

    @app.post(f"{API_PREFIX}/contract-review/commands/{{message_id}}/confirm")
    async def contract_review_confirm(request: Request, message_id: str) -> JSONResponse:
        ctx = _context_from_runtime(
            app_services, request, {}, req_method=ReqMethod.CHAT_SEND,
            sink=UnaryHTTPSink(), is_stream=False,
        )
        return await _runtime_contract_review_confirm(request, ctx.request, message_id)

    @app.post(f"{API_PREFIX}/contract-review/commands/{{message_id}}/supplement-decision")
    async def contract_review_supplement_decision(request: Request, message_id: str) -> JSONResponse:
        ctx = _context_from_runtime(
            app_services, request, {}, req_method=ReqMethod.CHAT_SEND,
            sink=UnaryHTTPSink(), is_stream=False,
        )
        return await _runtime_contract_review_supplement_decision(request, ctx.request, message_id)

    @app.post(f"{API_PREFIX}/contract-review/commands/{{message_id}}/retry")
    async def contract_review_retry(request: Request, message_id: str) -> JSONResponse:
        ctx = _context_from_runtime(
            app_services, request, {}, req_method=ReqMethod.CHAT_SEND,
            sink=UnaryHTTPSink(), is_stream=False,
        )
        return await _runtime_contract_review_retry(request, ctx.request, message_id)

    @app.get(f"{API_PREFIX}/contract-review/commands/{{message_id}}/opinion-conflicts")
    @app.post(f"{API_PREFIX}/contract-review/commands/{{message_id}}/opinion-conflicts")
    async def contract_review_opinion_conflicts(request: Request, message_id: str) -> JSONResponse:
        ctx = _context_from_runtime(
            app_services, request, {}, req_method=ReqMethod.CHAT_SEND,
            sink=UnaryHTTPSink(), is_stream=False,
        )
        return await _runtime_contract_review_opinion_conflicts(request, ctx.request, message_id)

    @app.get(f"{API_PREFIX}/contract-review/commands/{{message_id}}/execution/{{kind}}")
    async def contract_review_execution(request: Request, message_id: str, kind: str) -> JSONResponse:
        ctx = _context_from_runtime(
            app_services, request, {}, req_method=ReqMethod.CHAT_SEND,
            sink=UnaryHTTPSink(), is_stream=False,
        )
        return await _runtime_contract_review_execution(request, ctx.request, message_id, kind)

    @app.get(f"{API_PREFIX}/contract-review/snapshot")
    async def contract_review_snapshot(request: Request) -> JSONResponse:
        ctx = _context_from_runtime(
            app_services, request, {}, req_method=ReqMethod.CHAT_SEND,
            sink=UnaryHTTPSink(), is_stream=False,
        )
        return await _runtime_contract_review_snapshot(request, ctx.request)

    @app.get(f"{API_PREFIX}/contract-review/events")
    async def contract_review_events(request: Request) -> JSONResponse:
        ctx = _context_from_runtime(
            app_services, request, {}, req_method=ReqMethod.CHAT_SEND,
            sink=UnaryHTTPSink(), is_stream=False,
        )
        return await _runtime_contract_review_snapshot(request, ctx.request, event_feed=True)

    @app.post(f"{API_PREFIX}/chat/resume")
    async def chat_resume(request: Request):
        return await _runtime_chat(app_services, request, ReqMethod.CHAT_RESUME)

    @app.get(f"{API_PREFIX}/events/stream")
    async def events_stream(request: Request) -> StreamingResponse:
        return StreamingResponse(
            _event_frames(request),
            media_type="text/event-stream",
        )

    _register_declared_routes(app, app_services)
    return app


async def _runtime_contract_review_snapshot(
    request: Request, agent_request: AgentRequest, *, event_feed: bool = False,
) -> JSONResponse:
    """Authorize one current view for either the snapshot or its event feed."""
    import os
    from pathlib import Path
    from stat import S_ISREG

    from jiuwenswarm.common import utils
    from jiuwenswarm.enterprise.tenant.tenant_identity import bind_control_tenant
    from jiuwenswarm.server.runtime.session.contract_review_chat_source import resolve_native_source_context
    from jiuwenswarm.server.runtime.session.contract_review_commands import (
        ContractReviewCommand,
        ContractReviewCommandStore,
        NativeSupplementDecision,
        NativeSupplementRequest,
        native_intake_binding,
        native_report_entity_id,
        native_roster_entity_id,
        native_roster_text,
    )
    from jiuwenswarm.server.runtime.session.contract_review_confirmation import _parse_confirmation, _parse_report_ref
    from jiuwenswarm.server.runtime.session.contract_review_feed import (
        ReviewEventQuery,
        public_review_event_page,
        review_view_tag,
        wait_for_review_head,
    )
    from jiuwenswarm.server.runtime.session.contract_review_intake_runner import SourceForbidden
    from jiuwenswarm.server.runtime.session.contract_review_projection import (
        read_review_head_readonly,
        read_review_snapshot_readonly,
    )

    def respond(payload: dict[str, Any], status: int = 200) -> JSONResponse:
        return _native_review_response(agent_request, payload, status)

    if not _trusted_contract_review_source(request, agent_request):
        return respond(_NATIVE_REVIEW_FORBIDDEN, 403)
    host_id = os.environ.get("REVIEW_NATIVE_HOST_ID", "").strip()
    if not host_id:
        return respond({"code": "CONTRACT_REVIEW_DISABLED"}, 503)
    actor, session_id = agent_request.user_id, agent_request.session_id
    if not session_id:
        return respond(_NATIVE_REVIEW_NOT_FOUND, 404)
    try:
        query = ReviewEventQuery.parse(request.query_params.multi_items()) if event_feed else None
    except ValueError:
        return respond({"code": "INVALID_REQUEST"}, 400)

    def projection_path() -> Path | None:
        path = utils.get_agent_sessions_dir().parent / "contract_review_commands.sqlite"
        sidecars = (path.with_name(path.name + suffix) for suffix in ("-journal", "-wal", "-shm"))
        if any(candidate.is_symlink() for candidate in (path.parent, path, *sidecars)):
            raise OSError("Invalid contract review database path")
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return None
        if not S_ISREG(mode):
            raise OSError("Invalid contract review database path")
        return path

    def read_head(project_id: str) -> int:
        path = projection_path()
        if path is None:
            return 0
        return read_review_head_readonly(path, host_id=host_id, session_id=session_id, project_id=project_id)

    def read_snapshot(project_id: str) -> tuple[
        dict[str, Any], dict[str, tuple[ContractReviewCommand, str, int]], dict[str, str], list[int],
    ]:
        public: dict[str, Any] = {"highSequence": 0, "members": [], "cards": [], "tasks": []}
        path = projection_path()
        if path is None:
            return public, {}, {}, []
        snapshot = read_review_snapshot_readonly(
            path, host_id=host_id, session_id=session_id, project_id=project_id,
            event_page=(query.after, query.limit) if query is not None else None,
        )
        high_sequence = snapshot["highSequence"]
        members, cards, tasks = snapshot["members"], snapshot["cards"], snapshot["tasks"]
        if (type(high_sequence) is not int or high_sequence < 0
                or not all(isinstance(bucket, list) for bucket in (members, cards, tasks))):
            raise ValueError("Invalid contract review snapshot")
        if not cards and (high_sequence or members or tasks):
            # No plan revision is available to authorize this nonempty scope.
            raise ValueError("Contract review snapshot has no plan references")
        public["highSequence"] = high_sequence

        def public_entity(item: dict[str, Any], kind: str, entity_id: str, payload: dict[str, Any]) -> dict[str, Any]:
            version, sequence = item.get("version"), item.get("sequence")
            if (item.get("kind") != kind or item.get("entity_id") != entity_id
                    or type(version) is not int or version < 1
                    or type(sequence) is not int or not 1 <= sequence <= high_sequence):
                raise ValueError("Invalid contract review snapshot entity")
            return {"kind": kind, "entity_id": entity_id, "version": version, "sequence": sequence, "payload": payload}

        coordinator = "review-coordinator"
        for member in members:
            if member.get("entity_id") == coordinator:
                public["members"].append(public_entity(
                    member, "member", coordinator, {"displayName": "Agent-Hub · 会审协调员"},
                ))

        checks = {}
        confirmation_cards = []
        for card in cards:
            refs = card.get("payload")
            if not isinstance(refs, dict):
                raise ValueError("Invalid contract review card")
            if refs.get("type") in ("report", "supplement-request", "supplement-decision"):
                confirmation_cards.append(card)
                continue
            message_id, intake_id, plan_id, rev = (refs.get(key) for key in ("messageId", "intakeId", "planId", "rev"))
            if (not all(isinstance(ref, str) and ref.strip() for ref in (message_id, intake_id, plan_id))
                    or type(rev) is not int or rev < 1):
                raise ValueError("Invalid contract review card references")
            command = ContractReviewCommandStore.read_scoped(
                path, host_id=host_id, actor_id=actor, session_id=session_id, message_id=message_id,
            )
            if command is None or (isinstance(command.target, dict) and command.target.get("project") != project_id):
                raise SourceForbidden("Contract review card is outside the current source")
            plan = _native_review_receipt_plan(command.receipt)
            if (not isinstance(command.target, dict) or command.branch != "intake"
                    or plan != (plan_id, rev) or command.receipt.get("intakeId") != intake_id):
                raise ValueError("Contract review card does not match the intake receipt")
            checks[message_id] = (command, *plan)
            public["cards"].append(public_entity(card, "card", f"{intake_id}:plan:{rev}", {
                "messageId": command.message_id, "intakeId": intake_id, "planId": plan_id, "rev": rev,
            }))
        if cards and not checks:
            raise ValueError("Contract review snapshot has no plan references")
        imported = ContractReviewCommandStore.read_imported_runs(
            path, host_id=host_id, actor_id=actor, session_id=session_id,
        ) if checks else {}
        confirmation_messages = set()
        # Resolve all plan references before accepting any cards from a confirmed run.
        for card in confirmation_cards:
            refs = card["payload"]
            message_id, plan_id, run_id, plan_rev = (refs.get(key) for key in ("messageId", "planId", "runId", "planRev"))
            if (not all(native_roster_text(value) for value in (message_id, plan_id, run_id))
                    or message_id not in checks or checks[message_id][1] != plan_id
                    or imported.get(message_id) != run_id
                    or type(plan_rev) is not int or not checks[message_id][2] <= plan_rev <= _NATIVE_REVIEW_MAX_REV):
                continue
            if refs["type"] == "report":
                ref = _parse_report_ref(refs)
                if ref is None:
                    continue
                revision, digest = ref
                entity_id = native_report_entity_id(run_id, revision)
                payload = {
                    "type": "report", "messageId": message_id, "planId": plan_id, "planRev": plan_rev,
                    "runId": run_id, "revision": revision, "digest": digest,
                }
            else:
                card_type = NativeSupplementDecision if refs["type"] == "supplement-decision" else NativeSupplementRequest
                supplement = card_type.parse(refs)
                if supplement is None or card.get("version") != 1:
                    continue
                entity_id = supplement.entity_id(run_id)
                payload = supplement.card_payload(message_id, plan_id, plan_rev, run_id)
                if card_type is NativeSupplementDecision and refs != payload:
                    continue
            if card.get("entity_id") != entity_id:
                continue
            public["cards"].append(public_entity(card, "card", entity_id, payload))
            confirmation_messages.add(message_id)
        if confirmation_cards:
            public["cards"].sort(key=lambda card: card["sequence"])

        for kind, bucket, items in (("member", "members", members), ("task", "tasks", tasks)):
            for item in items:
                raw = item.get("payload")
                if not isinstance(raw, dict):
                    continue
                fields = {
                    key: raw.get(key) for key in ("messageId", "planId", "runId", "memberId", "specialty", "expert")
                }
                if not all(native_roster_text(value) for value in fields.values()):
                    continue
                message_id, plan_id, run_id = fields["messageId"], fields["planId"], fields["runId"]
                if message_id not in checks or checks[message_id][1] != plan_id or imported.get(message_id) != run_id:
                    continue
                entity_id = native_roster_entity_id(run_id, fields["memberId"])
                if item.get("entity_id") != entity_id:
                    continue
                if kind == "task":
                    if raw.get("state") != "PENDING_DISPATCH":
                        continue
                    fields["state"] = "PENDING_DISPATCH"
                public[bucket].append(public_entity(item, kind, entity_id, fields))
                confirmation_messages.add(message_id)
        # The separate marker read can see an import committed after the snapshot.
        return (
            public, checks, {message_id: imported[message_id] for message_id in confirmation_messages},
            snapshot.get("eventSequences", []),
        )

    async def authorize_snapshot(project_id: str, tenant_key: str) -> tuple[dict[str, Any], list[int]] | JSONResponse:
        public, checks, imported, sequences = await asyncio.to_thread(read_snapshot, project_id)
        rosters: dict[str, dict[str, tuple[str, str]]] = {}
        for member in public["members"]:
            payload = member["payload"]
            if "messageId" in payload:
                rosters.setdefault(payload["messageId"], {})[payload["memberId"]] = (
                    payload["specialty"], payload["expert"],
                )

        by_message = {}
        report_proofs = set()
        supplement_proofs = {}
        for message_id, (command, plan_id, rev) in checks.items():
            if message_id not in imported:
                status = await _verify_native_review_plan(command, plan_id, rev)
                if status != 200:
                    if status == 404:
                        return respond(_NATIVE_REVIEW_NOT_FOUND, 404)
                    return respond(_NATIVE_REVIEW_UNAVAILABLE, 503)
                continue

            # The latest scoped GET both checks ACL and supplies live confirmation evidence.
            binding = native_intake_binding(command)
            if binding is None:
                return respond(_NATIVE_REVIEW_UNAVAILABLE, 503)
            result = await _request_native_review_plan(command, plan_id)
            status = result if isinstance(result, int) else result.status_code
            if status in (401, 403, 404):
                return respond(_NATIVE_REVIEW_NOT_FOUND, 404)
            if isinstance(result, int) or status != 200:
                return respond(_NATIVE_REVIEW_UNAVAILABLE, 503)
            plan = json.loads(result.content, object_pairs_hook=_confirmation_json_object)
            proof = _parse_confirmation(plan, command, binding)
            if proof is None or proof.run_id != imported[message_id]:
                return respond(_NATIVE_REVIEW_UNAVAILABLE, 503)
            roster = rosters.get(message_id, {})
            if {m["memberId"]: (m["specialty"], m["expert"]) for m in proof.members} != roster:
                return respond(_NATIVE_REVIEW_UNAVAILABLE, 503)
            by_message[message_id] = _public_native_review_activity(plan["confirmation"].get("activity"), roster)
            report_proofs.update(
                (message_id, plan_id, proof.plan_rev, proof.run_id, revision, digest)
                for revision, digest in proof.reports.items()
            )
            for supplement in (*proof.supplement_requests, *(proof.supplement_decisions or ())):
                key = (message_id, supplement.entity_id(proof.run_id))
                supplement_proofs[key] = supplement.card_payload(message_id, plan_id, proof.plan_rev, proof.run_id)

        visible_cards = []
        hidden_cards = []
        for card in public["cards"]:
            payload = card["payload"]
            if payload.get("type") == "report" and (
                payload["messageId"], payload["planId"], payload["planRev"], payload["runId"],
                payload["revision"], payload["digest"],
            ) not in report_proofs:
                hidden_cards.append(card["entity_id"])
                continue
            # Keep historical cards on disk; only show an exact, currently actionable match.
            if payload.get("type") in ("supplement-request", "supplement-decision") and payload != supplement_proofs.get(
                (payload["messageId"], card["entity_id"]),
            ):
                hidden_cards.append(card["entity_id"])
                continue
            visible_cards.append(card)
        public["cards"] = visible_cards

        for task in public["tasks"]:
            payload = task["payload"]
            message_id, member_id = payload["messageId"], payload["memberId"]
            activity = by_message.get(message_id, {}).get(member_id)
            if activity is not None and rosters[message_id][member_id] == (payload["specialty"], payload["expert"]):
                payload["activity"] = activity
        public["viewTag"] = review_view_tag((host_id, actor, session_id, project_id, tenant_key), hidden_cards, public["tasks"])
        # A session can be archived or rebound while Java checks its plans.
        await resolve_native_source_context(actor, session_id, expected_project=project_id)
        return public, sequences

    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + (query.wait_ms / 1000 if query is not None else 0)
        with bind_control_tenant(agent_request) as tenant_key:
            project_id = await resolve_native_source_context(actor, session_id)
            result = await authorize_snapshot(project_id, tenant_key)
            if isinstance(result, JSONResponse):
                return result
            view, sequences = result
            if query is None:
                return respond(view)
            page = public_review_event_page(query, view, sequences)
            if not page["resetRequired"] and not page["events"] and loop.time() < deadline:
                await wait_for_review_head(lambda: read_head(project_id), query.after, deadline)
                await resolve_native_source_context(actor, session_id, expected_project=project_id)
                result = await authorize_snapshot(project_id, tenant_key)
                if isinstance(result, JSONResponse):
                    return result
                page = public_review_event_page(query, *result)
            return respond(page)
    except SourceForbidden:
        return respond(_NATIVE_REVIEW_NOT_FOUND, 404)
    except Exception as exc:
        logger.warning("Native contract review snapshot unavailable (%s)", type(exc).__name__)
        return respond(_NATIVE_REVIEW_UNAVAILABLE, 503)


_NATIVE_REVIEW_MEMBER_STATES = (
    "PENDING_DISPATCH", "DISPATCHING", "PENDING_VERIFICATION", "DISPATCH_FAILED", "IN_REVIEW", "DELIVERED",
    "DELIVERY_FAILED", "PENDING_REVIEW", "INPUT_REQUIRED", "OWNER_REVIEW", "PENDING_RECONCILIATION", "FAILED",
)
_NATIVE_REVIEW_OPERATION_STATES = (
    "PENDING_DISPATCH", "DISPATCHING", "PENDING_VERIFICATION", "ACCEPTED", "DISPATCH_FAILED",
)
_NATIVE_REVIEW_OPINION_STATES = ("ACCEPTED", "PENDING_REVIEW", "REJECTED")
_NATIVE_REVIEW_OPINION_REASONS = (
    "ATTEMPT_MISMATCH", "BASIS_MATERIAL_REQUIRED", "BASIS_PAGE_INVALID", "BASIS_QUOTE_REQUIRED", "BASIS_REQUIRED",
    "BASIS_VERSION_REQUIRED", "BODY_VERSION_MISMATCH", "CITATION_ERROR", "CITATION_REJECTED", "CONTEXT_MISMATCH",
    "DIGEST_ERROR", "EXPECTED_REQUIRED", "EXPERT_MISMATCH", "FINDINGS_REQUIRED", "FINDING_EXPLANATION_REQUIRED",
    "FINDING_INVALID", "FINDING_ITEM_REQUIRED", "FINDING_RESULT_REQUIRED", "INVALID_OPINION", "MATERIALS_REQUIRED",
    "MATERIAL_INVALID", "MEMBER_MISMATCH", "OPINION_REQUIRED", "REFERENCE_NOT_SUPPLIED", "SCHEMA_UNSUPPORTED",
    "TASK_MISMATCH", "UNASSIGNED_MATERIAL",
)


def _public_native_review_activity(
    activity: object, roster: dict[str, tuple[str, str]],
) -> dict[str, dict[str, Any]]:
    """Project only live evidence for the already verified, durable roster."""
    from jiuwenswarm.server.runtime.session.contract_review_commands import native_roster_text

    if not isinstance(activity, list):
        return {}
    members: dict[str, dict[str, Any] | None] = {}
    for row in activity:
        if not isinstance(row, dict):
            continue
        member_id, attempt, member_state = row.get("memberId"), row.get("attempt"), row.get("memberState")
        if not isinstance(member_id, str) or member_id not in roster:
            continue
        # Do not choose arbitrarily between conflicting rows for the same member.
        if member_id in members:
            members[member_id] = None
            continue
        raw_operations = row.get("operations")
        if (type(attempt) is not int or attempt < 1 or member_state not in _NATIVE_REVIEW_MEMBER_STATES
                or not isinstance(raw_operations, list)):
            members[member_id] = None
            continue

        operations: dict[str, dict[str, Any] | None] = {}
        for operation in raw_operations:
            if not isinstance(operation, dict):
                continue
            key, action, op_attempt, state = (operation.get(field) for field in (
                "operationKey", "action", "attempt", "state",
            ))
            if (not native_roster_text(key) or action not in ("admit", "resume")
                    or type(op_attempt) is not int or op_attempt != attempt
                    or state not in _NATIVE_REVIEW_OPERATION_STATES):
                continue
            task_id = operation.get("taskId")
            if key in operations or (state == "ACCEPTED" and not native_roster_text(task_id)):
                operations[key] = None
                continue
            entry = {"operationKey": key, "action": action, "attempt": op_attempt, "state": state}
            if state == "ACCEPTED":
                entry["taskId"] = task_id
            operations[key] = entry

        evidence = {
            "memberId": member_id, "attempt": attempt, "memberState": member_state,
            "operations": [entry for entry in operations.values() if entry is not None],
        }
        # Only an exact retryable flag on a failed delivery may offer the retry action.
        if member_state == "DELIVERY_FAILED" and row.get("retryable") is True:
            evidence["retryable"] = True
        opinion = row.get("opinion")
        if isinstance(opinion, dict):
            state, revision = opinion.get("state"), opinion.get("revision")
            if state in _NATIVE_REVIEW_OPINION_STATES and type(revision) is int and revision > 0:
                evidence["opinion"] = {"state": state, "revision": revision}
                if state == "REJECTED" and opinion.get("reasonCode") in _NATIVE_REVIEW_OPINION_REASONS:
                    evidence["opinion"]["reasonCode"] = opinion["reasonCode"]
        members[member_id] = evidence
    return {member_id: evidence for member_id, evidence in members.items() if evidence is not None}


def _register_declared_routes(app: FastAPI, app_services: AppServices) -> None:
    """只注册已经有处理函数的专用网址。技能、插件、频道配置这些先不挂。"""
    from jiuwenswarm.extensions.runtime_management_extension.pod_rest_map import (
        declared_http_routes,
    )

    for method, verb, path in declared_http_routes():
        _add_declared_route(app, app_services, method, verb, path)
    _register_enterprise_expert_routes(app, app_services)
    history = _handler_for(ReqMethod.HISTORY_GET.value)
    if history is not None:
        app.add_api_route(
            f"{API_PREFIX}/sessions/{{session_id}}/history/stream",
            _make_method_endpoint(
                app_services, ReqMethod.HISTORY_GET.value, history, force_stream=True
            ),
            methods=["GET"],
            name="GET /sessions/{session_id}/history/stream",
        )


def _add_declared_route(app: FastAPI, app_services: AppServices, method: str, verb: str, path: str) -> None:
    handler = _handler_for(method)
    if handler is None:
        return
    app.add_api_route(
        f"{API_PREFIX}{path}",
        _make_method_endpoint(app_services, method, handler),
        methods=[verb],
        name=f"{verb} {path}",
    )


def _register_enterprise_expert_routes(app: FastAPI, app_services: AppServices) -> None:
    """企业版挂出专家包专用网址。不读取 Gateway 企业包。"""
    from jiuwenswarm.enterprise.edition import is_enterprise

    if not is_enterprise():
        return
    from jiuwenswarm.enterprise.capabilities.experts.http_dispatch import (
        expert_http_route_rows,
        install_expert_http_handlers,
    )
    from jiuwenswarm.server.dispatch import HANDLERS

    install_expert_http_handlers(HANDLERS)
    for method, verb, path in expert_http_route_rows():
        _add_declared_route(app, app_services, method, verb, path)


def _handler_for(method_name: str):
    """注册网址时就定下处理函数。聊天交给聊天适配，其余直接用处理函数表里的那一个。"""
    from jiuwenswarm.server.dispatch import HANDLERS

    try:
        req_method = ReqMethod(method_name)
    except ValueError:
        return None
    if http_chat.is_http_chat_method(req_method):
        return http_chat.handle_http_chat
    return HANDLERS.get(req_method)


def _make_method_endpoint(
    app_services: AppServices,
    method_name: str,
    handler,
    *,
    force_stream: bool = False,
):
    async def endpoint(request: Request):
        return await _serve_method(
            app_services,
            request,
            method_name,
            handler,
            force_stream=force_stream,
        )

    endpoint.__name__ = "http_" + method_name.replace(".", "_")
    return endpoint


async def _serve_method(
    app_services: AppServices,
    request: Request,
    method_name: str,
    handler,
    *,
    force_stream: bool,
):
    """专用网址直接调用注册时定下的处理函数。路径和查询里的参数并进请求体。"""
    try:
        req_method = ReqMethod(method_name)
    except ValueError:
        return JSONResponse(
            {
                "request_id": _header(request, "x-request-id", "http"),
                "ok": False,
                "error": {
                    "code": "UNKNOWN_METHOD",
                    "message": method_name,
                    "details": {},
                },
            }
        )
    params: dict[str, Any] = dict(request.query_params)
    params.update(dict(request.path_params or {}))
    params.update(await _read_json(request))
    is_stream = force_stream or _wants_stream(request)
    sink = SSESink() if is_stream else UnaryHTTPSink()
    ctx = _context_from_runtime(
        app_services,
        request,
        params,
        req_method=req_method,
        sink=sink,
        is_stream=is_stream,
    )
    if is_stream:
        return _stream_response(ctx, handler)
    await invoke_unary(ctx, handler)
    return JSONResponse(
        _client_json(ctx.sink.body or {}),
        status_code=ctx.sink.status_code,
    )


async def _stop_background_chat(task: asyncio.Task[None]) -> None:
    """流结束时等后台聊天收尾；客户端断开时先把它停掉。

    Python 3.11 起，当前任务已被取消时，``finally`` 里的 ``await`` 会马上再抛
    「已取消」，后台任务就没人取消、也没人等待。先把这次取消暂存起来，等后台
    停稳，再把取消还回去，让这次网页请求仍然按断开结束。

    正常读完时不要取消。取消只发生在请求本身已被取消，或生成器被关掉
    （客户端中途离开，生成器收到 GeneratorExit）的时候。
    """
    current = asyncio.current_task()
    abandoned = sys.exception() is not None or (
        current is not None and current.cancelling() > 0
    )
    if abandoned and not task.done():
        task.cancel()
    parked = 0
    if abandoned and current is not None:
        while current.cancelling():
            current.uncancel()
            parked += 1
    try:
        await task
    except asyncio.CancelledError:
        if not abandoned:
            raise
    finally:
        if current is not None:
            for _ in range(parked):
                current.cancel()


async def _runtime_chat(app_services: AppServices, request: Request, req_method: ReqMethod):
    """runtime 客户端的聊天。请求体是业务参数，身份在请求头里。"""
    body = await _read_json(request)
    is_stream = _wants_stream(request)
    sink = SSESink() if is_stream else UnaryHTTPSink()
    ctx = _context_from_runtime(
        app_services,
        request,
        body,
        req_method=req_method,
        sink=sink,
        is_stream=is_stream,
    )
    if req_method == ReqMethod.CHAT_SEND and "contract_review" in body:
        return await _runtime_contract_review(request, ctx.request, sink)
    if is_stream:
        return _stream_response(ctx, http_chat.handle_http_chat)
    await invoke_unary(ctx, http_chat.handle_http_chat)
    return JSONResponse(_client_json(ctx.sink.body or {}), status_code=ctx.sink.status_code)


def _trusted_contract_review_source(request: Request, agent_request: AgentRequest) -> bool:
    import hmac
    import os

    token = os.environ.get("JIUWENSWARM_GATEWAY_INTERNAL_TOKEN", "")
    supplied = request.headers.getlist("x-jiuwen-gateway-internal")
    return bool(agent_request.user_id and token.strip() and len(supplied) == 1 and hmac.compare_digest(
        supplied[0].encode("latin-1"), token.encode("utf-8"),
    ))


def _native_review_http_client():
    from contextlib import asynccontextmanager

    import httpx

    @asynccontextmanager
    async def owned_client():
        async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
            yield client

    return owned_client()


async def _request_native_review_plan(
    command: Any, plan_id: str, rev: int | None = None, *, digest: str | None = None, edit: bytes | None = None,
    refresh: int | None = None,
):
    from urllib.parse import quote

    from jiuwenswarm.common import utils
    from jiuwenswarm.server.runtime.session.contract_review_commands import ContractReviewCommandStore

    queue = utils.get_agent_sessions_dir().parent / "contract_review_commands.sqlite"
    ownership = ContractReviewCommandStore.route_of(queue, command.message_id)
    if ownership is not None and ownership[0] == "HUB":
        import os

        import httpx

        from jiuwenswarm.server.runtime.session.contract_review_chat_source import authorize_native_intake
        from jiuwenswarm.server.runtime.session.contract_review_hub_client import (
            ContractReviewHubClient,
            HubRpcError,
            configured_signing_key,
        )

        hub_url = os.getenv("REVIEW_HUB_URL", "").strip()
        if not hub_url:
            return 503
        signing_key = configured_signing_key()
        authorizer = None
        if signing_key is not None:
            from functools import partial
            authorizer = partial(authorize_native_intake, signing_key=signing_key)
        try:
            async with ContractReviewHubClient(
                hub_url, token=os.getenv("REVIEW_HUB_TOKEN", ""), command_store_path=queue,
                token_authorizer=authorizer,
            ) as hub:
                if digest is not None:
                    result = await hub.confirm_plan(command, {
                        "planId": plan_id, "expectedRevision": rev,
                    })
                    status = 200 if result.get("replay") is True else 201
                elif edit is not None:
                    body = json.loads(edit)
                    revision = body.pop("rev")
                    result = await hub.revise_plan(command, {
                        "planId": plan_id, "expectedRevision": revision, "edit": body,
                    })
                    status = 200
                elif refresh is not None:
                    return 400
                else:
                    result = await hub.get_task(command)
                    status = 200
            task = result.get("task") if isinstance(result.get("task"), dict) else result
            return httpx.Response(status, json=task)
        except HubRpcError as exc:
            status = 409 if exc.code in (-32001, -32002) else 503
            return httpx.Response(status, json={"code": "REVISION_CONFLICT" if status == 409 else "HUB_UNAVAILABLE"})
        except (httpx.HTTPError, ValueError, OSError):
            return 503

    if plan_id in (".", ".."):
        return 404
    path = f"/plans/{quote(plan_id, safe='')}"
    post_body = None
    if digest is not None:
        path += "/confirm"
        post_body = {"rev": rev, "digest": digest}
    elif refresh is not None:
        # The caller's own revision tells Java which state it may rebuild.
        path += "/refresh"
        post_body = {"rev": refresh}
    elif rev is not None:
        path += f"/revisions/{quote(str(rev), safe='')}"
    return await _request_native_review_api(command, path, post_body=post_body, edit=edit)


async def _request_native_review_api(
    command: Any, path: str, *, post_body: dict[str, Any] | None = None, edit: bytes | None = None,
):
    import os
    from contextlib import nullcontext
    from urllib.parse import quote

    import httpx

    from jiuwenswarm.server.runtime.session.contract_review_chat_source import authorize_native_intake

    base_url = os.getenv("REVIEW_API_URL", "").strip()
    signing_key = os.getenv("REVIEW_WORKBENCH_SIGNING_KEY", "").encode("utf-8")
    if not base_url or not signing_key:
        return 503
    project = command.target["project"]
    if project in (".", ".."):
        return 404
    token = await authorize_native_intake(command, signing_key)
    try:
        base = httpx.URL(base_url)
        if (base.scheme not in ("http", "https") or not base.host
                or base.userinfo or base.query or base.fragment):
            return 503
        scoped_path = f"/v1/projects/{quote(project, safe='')}{path}"
        url = base.copy_with(raw_path=base.raw_path.rstrip(b"/") + scoped_path.encode("ascii"))
        headers = {"Authorization": f"Bearer {token}"}
        client_scope = _native_review_http_client()
        if isinstance(client_scope, httpx.AsyncClient):
            client_scope = nullcontext(client_scope)
        async with client_scope as client:
            if edit is not None:
                headers["Content-Type"] = "application/json"
                return await client.patch(url, content=edit, headers=headers, auth=None, follow_redirects=False)
            if post_body is None:
                return await client.get(url, headers=headers, auth=None, follow_redirects=False)
            return await client.post(url, json=post_body, headers=headers, auth=None, follow_redirects=False)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        return 503


_NATIVE_REVIEW_EXECUTION_PARAMS = {
    "graph": {"runId"},
    "report": {"runId", "revision"},
    "opinion": {"runId", "memberId", "attempt", "revision"},
    "attempts": {"runId", "memberId"},
    "steps": {"runId", "memberId", "attempt"},
    "step": {"runId", "memberId", "attempt", "seq"},
    "evidence": {"runId", "memberId", "attempt", "seq", "ref"},
}
_NATIVE_REVIEW_MAX_CURSOR = (1 << 53) - 1
_NATIVE_REVIEW_MAX_JAVA_INT = 2_147_483_647
_NATIVE_REVIEW_GRAPH_NODE_FIELDS = {
    "id": str, "kind": str, "label": str, "bodyVersion": str, "specialty": str, "expert": str,
    "activeAttempt": int, "state": str, "status": str, "updatedAt": str, "reason": str,
    "outstandingMemberIds": list,
}
_NATIVE_REVIEW_TRACE_SYNC_FIELDS = {
    "sourceHighSeq": int, "finalSeq": int, "contiguousSeq": int, "syncState": str, "lastSyncedAt": str,
}
_NATIVE_REVIEW_TRACE_EVENT_FIELDS = {
    "seq": int, "stepId": str, "parentStepId": str, "kind": str, "phase": str, "toolName": str,
    "occurredAt": str, "safeError": str, "inputRefs": list, "outputRefs": list,
}


def _native_review_execution_scope(
    request: Request, kind: str,
) -> tuple[str, str | None, int | None, str, tuple[str, int, int] | None, tuple[int, int] | None]:
    """Parse the query; the numeric keys are a step sequence, report or opinion revision."""
    import re
    from urllib.parse import quote

    pairs = request.query_params.multi_items()
    params = dict(pairs)
    required = _NATIVE_REVIEW_EXECUTION_PARAMS[kind]
    allowed = required | {"after"} if kind == "steps" else required
    if len(pairs) != len(params) or not required <= params.keys() <= allowed:
        raise ValueError("Invalid execution query fields")

    def number(key: str, minimum: int, maximum: int) -> int:
        raw = params[key]
        if len(raw) > len(str(maximum)) or not re.fullmatch(r"0|[1-9][0-9]*", raw):
            raise ValueError("Invalid execution query integer")
        value = int(raw)
        if not minimum <= value <= maximum:
            raise ValueError("Execution query integer out of range")
        return value

    run_id = params["runId"]
    member_id = params.get("memberId")
    for value in (run_id, member_id):
        if value is not None and not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
            raise ValueError("Invalid execution identifier")
    if kind == "report":
        return run_id, None, number("revision", 1, _NATIVE_REVIEW_MAX_JAVA_INT), "", None, None
    path = f"/runs/{run_id}"
    if member_id is None:
        return run_id, None, None, path + "/graph", None, None
    path += f"/members/{member_id}/attempts"
    if kind == "attempts":
        return run_id, member_id, None, path, None, None
    attempt = number("attempt", 1, _NATIVE_REVIEW_MAX_JAVA_INT)
    if kind == "opinion":
        # The signed opinion read keeps both keys for the exact response check.
        revision = number("revision", 1, _NATIVE_REVIEW_MAX_JAVA_INT)
        return run_id, member_id, None, "", None, (attempt, revision)
    path += f"/{attempt}/steps"
    if kind == "steps":
        after = number("after", 0, _NATIVE_REVIEW_MAX_CURSOR) if "after" in params else 0
        return run_id, member_id, None, f"{path}?after={after}", None, None
    seq = number("seq", 1, _NATIVE_REVIEW_MAX_CURSOR)
    path += f"/{seq}"
    evidence_ref = None
    if kind == "evidence":
        ref = params["ref"]
        match = re.fullmatch(r"([A-Za-z0-9_-][A-Za-z0-9._-]{0,127})@[Vv]?([1-9][0-9]{0,9}):[pP]?([1-9][0-9]{0,9})", ref)
        if match is None:
            raise ValueError("Invalid execution evidence reference")
        material_id, raw_version, raw_page = match.groups()
        version, page = int(raw_version), int(raw_page)
        if max(version, page) > _NATIVE_REVIEW_MAX_JAVA_INT:
            raise ValueError("Execution evidence reference out of range")
        evidence_ref = (material_id, version, page)
        # Java checks this exact reference and reads the page in one step-scoped snapshot.
        path += f"/evidence?ref={quote(ref, safe='')}"
    return run_id, member_id, seq, path, evidence_ref, None


def _native_review_execution_body(result: Any) -> dict[str, Any] | int:
    status = result if isinstance(result, int) else result.status_code
    if status in (401, 403, 404):
        return 404
    if status == 400:
        return 400
    if isinstance(result, int) or status != 200:
        return 503
    body = json.loads(result.content, object_pairs_hook=_confirmation_json_object)
    if not isinstance(body, dict):
        raise ValueError("Invalid execution response")
    return body


def _native_review_execution_fields(body: dict[str, Any], fields: dict[str, type]) -> dict[str, Any]:
    public = {}
    for key, expected in fields.items():
        if key not in body:
            continue
        value = body[key]
        if value is not None and (type(value) is not expected
                                  or (expected is list and any(not isinstance(ref, str) for ref in value))):
            raise ValueError("Invalid execution response field")
        public[key] = value
    return public


def _native_review_execution_rows(body: dict[str, Any], field: str) -> list[dict[str, Any]]:
    rows = body.get(field)
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("Invalid execution response rows")
    return rows


def _public_native_review_graph(
    graph: dict[str, Any], plan_id: str, rev: int, roster: dict[str, tuple[str, str]],
) -> dict[str, Any]:
    from jiuwenswarm.server.runtime.session.contract_review_commands import native_roster_text

    if graph.get("planId") != plan_id or type(graph.get("rev")) is not int or graph["rev"] != rev:
        raise ValueError("Execution graph does not match the confirmed plan")

    nodes = []
    node_ids = set()
    members = {}
    for row in _native_review_execution_rows(graph, "nodes"):
        node = _native_review_execution_fields(row, _NATIVE_REVIEW_GRAPH_NODE_FIELDS)
        node_id, kind = node.get("id"), node.get("kind")
        if not native_roster_text(node_id) or not native_roster_text(kind) or node_id in node_ids:
            raise ValueError("Invalid execution graph node")
        if kind == "member":
            members[node_id] = (node.get("specialty"), node.get("expert"))
        if any(member_id not in roster for member_id in (node.get("outstandingMemberIds") or [])):
            raise ValueError("Invalid outstanding member in execution graph")
        nodes.append(node)
        node_ids.add(node_id)
    if members != roster:
        raise ValueError("Execution graph does not match the confirmed roster")

    edges = []
    for row in _native_review_execution_rows(graph, "edges"):
        edge = _native_review_execution_fields(row, {"from": str, "to": str})
        if any(edge.get(key) not in node_ids for key in ("from", "to")):
            raise ValueError("Invalid execution graph edge")
        edges.append(edge)
    public = _native_review_execution_fields(graph, {"planId": str, "rev": int, "bodyVersion": str})
    return {**public, "nodes": nodes, "edges": edges}


def _public_native_review_step(body: dict[str, Any], requested_seq: int | None = None) -> dict[str, Any]:
    seq, kind = body.get("seq"), body.get("kind")
    if (type(seq) is not int or not 1 <= seq <= _NATIVE_REVIEW_MAX_CURSOR
            or (requested_seq is not None and seq != requested_seq)):
        raise ValueError("Invalid execution step identity")
    redacted = body.get("redacted", False)
    if type(redacted) is not bool:
        raise ValueError("Invalid execution step redaction")
    has_kind = isinstance(kind, str) and bool(kind.strip())
    if redacted:
        public = {"seq": seq, "redacted": True}
        if has_kind:
            public["kind"] = kind
        return public
    if not has_kind:
        raise ValueError("Invalid execution step identity")
    return _native_review_execution_fields(body, _NATIVE_REVIEW_TRACE_EVENT_FIELDS)


def _public_native_review_trace(kind: str, body: dict[str, Any], seq: int | None) -> dict[str, Any]:
    if kind == "step":
        return _public_native_review_step(body, seq)
    if kind == "attempts":
        public = _native_review_execution_fields(body, {"activeAttempt": int})
        public["attempts"] = [
            _native_review_execution_fields(row, {"attempt": int, "startedAt": str, **_NATIVE_REVIEW_TRACE_SYNC_FIELDS})
            for row in _native_review_execution_rows(body, "attempts")
        ]
        return public
    public = _native_review_execution_fields(body, {
        **_NATIVE_REVIEW_TRACE_SYNC_FIELDS, "nextCursor": int, "hasMore": bool,
    })
    public["events"] = [_public_native_review_step(row) for row in _native_review_execution_rows(body, "events")]
    return public


def _public_native_review_evidence(body: dict[str, Any], ref: tuple[str, int, int]) -> dict[str, Any]:
    material_id, version, page = (body.get(key) for key in ("materialId", "version", "page"))
    text = body.get("text")
    if (type(version) is not int or type(page) is not int or not isinstance(text, str)
            or (material_id, version, page) != ref):
        raise ValueError("Execution evidence does not match the requested page")
    return {"materialId": material_id, "version": version, "page": page, "text": text}


def _native_review_report_fields(body: dict[str, Any], fields: dict[str, type]) -> dict[str, Any]:
    public = {}
    for key, expected in fields.items():
        value = body.get(key)
        if type(value) is not expected or (expected is int and not 1 <= value <= _NATIVE_REVIEW_MAX_JAVA_INT):
            raise ValueError("Invalid native report field")
        if expected is str:
            value.encode("utf-8")
        public[key] = value
    return public


def _public_native_review_findings(body: dict[str, Any]) -> dict[str, Any]:
    """Allowlist the opinion findings and the single material citation each carries."""
    opinion = body.get("opinion")
    if not isinstance(opinion, dict):
        raise ValueError("Invalid native opinion body")
    findings = []
    for row in _native_review_execution_rows(opinion, "findings"):
        finding = _native_review_report_fields(row, {"item": str, "result": str})
        if "comment" in row:
            finding.update(_native_review_report_fields(row, {"comment": str}))
        basis = row.get("basis")
        if not isinstance(basis, dict):
            raise ValueError("Invalid native opinion citation")
        finding["basis"] = _native_review_report_fields(basis, {
            "materialId": str, "version": str, "page": int, "quote": str,
        })
        findings.append(finding)
    return {"findings": findings}


def _public_native_review_report(
    body: dict[str, Any], plan_id: str, plan_rev: int, revision: int, digest: str,
    roster: dict[str, tuple[str, str]],
) -> dict[str, Any]:
    public = _native_review_report_fields(body, {
        "planId": str, "rev": int, "revision": int, "digest": str, "bodyVersion": str,
        "instruction": str, "requiresReview": bool,
    })
    if (public["planId"], public["rev"], public["revision"], public["digest"]) != (plan_id, plan_rev, revision, digest):
        raise ValueError("Native report does not match the confirmed reference")

    opinions = []
    seen = set()
    for row in _native_review_execution_rows(body, "opinions"):
        entry = _native_review_report_fields(row, {"member": str, "expert": str, "attempt": int, "revision": int})
        member = entry["member"]
        if member in seen or member not in roster or entry["expert"] != roster[member][1]:
            raise ValueError("Native report does not match the confirmed roster")
        seen.add(member)
        opinions.append({**entry, "opinion": _public_native_review_findings(row)})
    if seen != roster.keys():
        raise ValueError("Native report is missing confirmed members")
    return {**public, "opinions": opinions}


def _public_native_review_opinion(
    body: dict[str, Any], member_id: str, attempt: int, revision: int,
    roster: dict[str, tuple[str, str]],
) -> dict[str, Any]:
    """Check the signed opinion identity before publishing only its findings."""
    entry = _native_review_report_fields(body, {
        "member": str, "expert": str, "attempt": int, "revision": int,
    })
    if (entry["member"], entry["attempt"], entry["revision"]) != (member_id, attempt, revision):
        raise ValueError("Native opinion does not match the requested reference")
    if member_id not in roster or entry["expert"] != roster[member_id][1]:
        raise ValueError("Native opinion does not match the confirmed roster")
    return {**entry, "opinion": _public_native_review_findings(body)}


async def _runtime_contract_review_execution(
    request: Request, agent_request: AgentRequest, message_id: str, kind: str,
) -> JSONResponse:
    import sqlite3
    from urllib.parse import urlencode

    from jiuwenswarm.common import utils
    from jiuwenswarm.enterprise.tenant.tenant_identity import bind_control_tenant
    from jiuwenswarm.server.runtime.session.contract_review_chat_source import recheck_native_source
    from jiuwenswarm.server.runtime.session.contract_review_commands import ContractReviewCommandStore, native_intake_binding
    from jiuwenswarm.server.runtime.session.contract_review_confirmation import _parse_confirmation

    errors = {
        400: {"code": "INVALID_REQUEST"}, 404: _NATIVE_REVIEW_NOT_FOUND, 503: _NATIVE_REVIEW_UNAVAILABLE,
    }

    def fail(status: int) -> JSONResponse:
        return _native_review_response(agent_request, errors[status], status)

    if not _trusted_contract_review_source(request, agent_request):
        return _native_review_response(agent_request, _NATIVE_REVIEW_FORBIDDEN, 403)
    if kind not in _NATIVE_REVIEW_EXECUTION_PARAMS:
        return fail(404)
    try:
        run_id, member_id, detail_number, path, evidence_ref, opinion_ref = (
            _native_review_execution_scope(request, kind)
        )
    except ValueError:
        return fail(400)

    command = await _lookup_native_review_command(agent_request, message_id)
    if isinstance(command, JSONResponse):
        return command
    binding = native_intake_binding(command)
    if binding is None:
        return fail(404)
    _, _, plan_id, _ = binding

    try:
        with bind_control_tenant(agent_request):
            # A current signed GET checks project access and supplies the durable source proof.
            plan = _native_review_execution_body(await _request_native_review_plan(command, plan_id))
            if isinstance(plan, int):
                return fail(503 if kind == "report" and plan == 400 else plan)
            proof = _parse_confirmation(plan, command, binding)
            if proof is None or proof.run_id != run_id:
                return fail(404)
            roster = {row["memberId"]: (row["specialty"], row["expert"]) for row in proof.members}
            if member_id is not None and member_id not in roster:
                return fail(404)

            source = urlencode({
                "hostInstance": command.host_id, "sessionId": command.session_id, "messageId": command.message_id,
            })
            report_ref = None
            if kind == "report":
                revision = detail_number
                if revision is None or revision not in proof.reports:
                    return fail(404)
                digest = proof.reports[revision]
                queue = utils.get_agent_sessions_dir().parent / "contract_review_commands.sqlite"
                if not await asyncio.to_thread(
                    ContractReviewCommandStore.has_native_report_card, queue, command, proof.run_id,
                    plan_rev=proof.plan_rev, revision=revision, digest=digest,
                ):
                    return fail(404)
                path = f"/runs/{proof.run_id}/reports/{revision}/native?{source}"
                report_ref = (revision, digest)
            elif opinion_ref is not None and member_id is not None:
                attempt, revision = opinion_ref
                path = (f"/runs/{proof.run_id}/members/{member_id}/attempts/{attempt}"
                        f"/opinions/{revision}/native?{source}")

            result = _native_review_execution_body(await _request_native_review_api(command, path))
            if isinstance(result, int):
                return fail(503 if (report_ref is not None or opinion_ref is not None) and result == 400 else result)
            if report_ref is not None:
                revision, digest = report_ref
                view = _public_native_review_report(result, plan_id, proof.plan_rev, revision, digest, roster)
            elif opinion_ref is not None and member_id is not None:
                attempt, revision = opinion_ref
                view = _public_native_review_opinion(result, member_id, attempt, revision, roster)
            elif kind == "graph":
                view = _public_native_review_graph(result, plan_id, plan["rev"], roster)
            elif evidence_ref is not None:
                view = _public_native_review_evidence(result, evidence_ref)
            else:
                view = _public_native_review_trace(kind, result, detail_number)
            await recheck_native_source(command)
        return _native_review_response(agent_request, {"messageId": command.message_id, "runId": run_id, "view": view})
    except PermissionError:
        return fail(404)
    except (OSError, sqlite3.Error, ValueError, RecursionError):
        return fail(503)


_NATIVE_REVIEW_RETRY_FIELDS = frozenset({"runId", "memberId", "attempt", "reason"})
# Only these Java conflict codes may reach the caller. Raw provider errors are never copied.
# Java answers a retry on an advanced run and a revoked expert grant with 409 on this route,
# so both join the existing refusals; every other code still collapses to RETRY_CONFLICT.
_NATIVE_REVIEW_RETRY_CONFLICT_CODES = frozenset({
    "RETRY_CONFLICT", "ATTEMPT_STALE", "MEMBER_NOT_RETRYABLE", "ADMISSION_UNCERTAIN", "RUN_FROZEN",
    "RUN_NOT_RETRYABLE", "EXPERT_GRANT_REVOKED",
})
_NATIVE_REVIEW_RETRY_REVOKED_CODES = frozenset({"EXPERT_GRANT_REVOKED"})
_NATIVE_REVIEW_RETRY_MAX_BODY_BYTES = 64 * 1024
_NATIVE_REVIEW_RETRY_MAX_REASON = 4096
_NATIVE_REVIEW_RETRY_ROUTE_ID = r"[A-Za-z0-9_-]{1,128}"


def _native_review_retry_request_key(
    command: Any, project: str, run_id: str, member_id: str, prior_attempt: int, reason: str,
) -> str:
    """Derive the stable idempotency key Java compares for one exact retry request.

    The same UI action reconnects to the same key, so the host neither persists a
    client key nor forwards the client identity.
    """
    import hashlib

    identity = json.dumps([
        command.host_id, command.actor_id, command.session_id, command.message_id,
        project, run_id, member_id, prior_attempt, reason,
    ], separators=(",", ":"))
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


async def _runtime_contract_review_retry(
    request: Request, agent_request: AgentRequest, message_id: str,
) -> JSONResponse:
    """Forward one idempotent member retry through the original command's scope."""
    import re
    import sqlite3
    from urllib.parse import urlencode

    from jiuwenswarm.enterprise.tenant.tenant_identity import bind_control_tenant
    from jiuwenswarm.server.runtime.session.contract_review_chat_source import _text, recheck_native_source
    from jiuwenswarm.server.runtime.session.contract_review_commands import native_intake_binding
    from jiuwenswarm.server.runtime.session.contract_review_confirmation import _parse_confirmation

    def respond(payload: dict[str, Any], status: int = 200) -> JSONResponse:
        return _native_review_response(agent_request, payload, status)

    if not _trusted_contract_review_source(request, agent_request):
        return respond(_NATIVE_REVIEW_FORBIDDEN, 403)

    raw = await request.body()
    try:
        body = json.loads(
            raw, object_pairs_hook=_confirmation_json_object,
        ) if len(raw) <= _NATIVE_REVIEW_RETRY_MAX_BODY_BYTES else None
    except (ValueError, RecursionError):
        body = None
    if not isinstance(body, dict) or body.keys() != _NATIVE_REVIEW_RETRY_FIELDS:
        return respond({"code": "INVALID_REQUEST"}, 400)
    run_id, member_id, prior_attempt, reason = (body[key] for key in ("runId", "memberId", "attempt", "reason"))
    if (not isinstance(run_id, str) or re.fullmatch(_NATIVE_REVIEW_RETRY_ROUTE_ID, run_id) is None
            or not isinstance(member_id, str) or re.fullmatch(_NATIVE_REVIEW_RETRY_ROUTE_ID, member_id) is None
            or type(prior_attempt) is not int or not 1 <= prior_attempt < _NATIVE_REVIEW_MAX_JAVA_INT
            or not _text(reason, _NATIVE_REVIEW_RETRY_MAX_REASON)):
        return respond({"code": "INVALID_REQUEST"}, 400)

    command = await _lookup_native_review_command(agent_request, message_id)
    if isinstance(command, JSONResponse):
        return command
    binding = native_intake_binding(command)
    if binding is None:
        return respond(_NATIVE_REVIEW_NOT_FOUND, 404)
    project, plan_id = binding[0], binding[2]
    request_key = _native_review_retry_request_key(command, project, run_id, member_id, prior_attempt, reason)

    try:
        with bind_control_tenant(agent_request):
            # The current signed GET proves project access and the exact confirmed run/member.
            plan = _native_review_execution_body(await _request_native_review_plan(command, plan_id))
            if isinstance(plan, int):
                return respond(_NATIVE_REVIEW_NOT_FOUND, 404) if plan == 404 else respond(
                    _NATIVE_REVIEW_UNAVAILABLE, 503)
            proof = _parse_confirmation(plan, command, binding)
            if proof is None or proof.run_id != run_id:
                return respond(_NATIVE_REVIEW_NOT_FOUND, 404)
            if member_id not in {row["memberId"] for row in proof.members}:
                return respond(_NATIVE_REVIEW_NOT_FOUND, 404)

            source = urlencode({
                "hostInstance": command.host_id, "sessionId": command.session_id,
                "messageId": command.message_id,
            })
            # The source may have been archived or rebound while Java checked the plan.
            await recheck_native_source(command)
            result = await _request_native_review_api(
                command, f"/runs/{run_id}/members/{member_id}/retry/native?{source}",
                post_body={"attempt": prior_attempt, "requestKey": request_key, "reason": reason},
            )
            status = result if isinstance(result, int) else result.status_code
            if status in (403, 409):
                try:
                    refusal = result.json()
                except (ValueError, RecursionError):
                    refusal = None
                code = refusal.get("code") if isinstance(refusal, dict) else None
                if status == 403:
                    if code in _NATIVE_REVIEW_RETRY_REVOKED_CODES:
                        return respond({"code": code}, 403)
                    return respond(_NATIVE_REVIEW_NOT_FOUND, 404)
                if code not in _NATIVE_REVIEW_RETRY_CONFLICT_CODES:
                    code = "RETRY_CONFLICT"
                return respond({"code": code}, 409)
            if status not in (200, 201):
                outcome = _native_review_execution_body(result)
                if outcome == 404:
                    return respond(_NATIVE_REVIEW_NOT_FOUND, 404)
                if outcome == 400:
                    return respond({"code": "INVALID_REQUEST"}, 400)
                return respond(_NATIVE_REVIEW_UNAVAILABLE, 503)
            try:
                receipt = json.loads(result.content, object_pairs_hook=_confirmation_json_object)
            except (ValueError, RecursionError):
                return respond(_NATIVE_REVIEW_UNAVAILABLE, 503)
            if not isinstance(receipt, dict):
                return respond(_NATIVE_REVIEW_UNAVAILABLE, 503)
            attempt = receipt.get("attempt")
            # An exact replay of this request reports the one new attempt, never another one.
            if (receipt.get("project") != project or receipt.get("memberId") != member_id
                    or ("runId" in receipt and receipt["runId"] != run_id)
                    or type(attempt) is not int or attempt != prior_attempt + 1):
                return respond(_NATIVE_REVIEW_UNAVAILABLE, 503)
            await recheck_native_source(command)
        return respond({
            "messageId": command.message_id, "runId": run_id, "memberId": member_id,
            "priorAttempt": prior_attempt, "attempt": attempt,
        })
    except PermissionError:
        return respond(_NATIVE_REVIEW_NOT_FOUND, 404)
    except (OSError, sqlite3.Error, ValueError, RecursionError):
        return respond(_NATIVE_REVIEW_UNAVAILABLE, 503)


_NATIVE_REVIEW_CONFLICT_QUERY = frozenset({"runId", "memberId", "attempt"})
_NATIVE_REVIEW_CONFLICT_FIELDS = frozenset({
    "runId", "memberId", "attempt", "expectedRevision", "digest", "decision", "reason",
})
_NATIVE_REVIEW_CONFLICT_DECISIONS = ("restore", "adopt")
# OpinionConflictEndpoint takes one small decision body and one bounded conflict set.
_NATIVE_REVIEW_CONFLICT_MAX_BODY_BYTES = 64 * 1024
_NATIVE_REVIEW_CONFLICT_MAX_REASON = 4096
_NATIVE_REVIEW_CONFLICT_MAX_CONFLICTS = 64
_NATIVE_REVIEW_CONFLICT_ROUTE_ID = r"[A-Za-z0-9_-]{1,128}"
# Java names why the caller's own action was refused; every other code stays opaque.
_NATIVE_REVIEW_CONFLICT_CODES = frozenset({
    "REVISION_STALE", "ATTEMPT_STALE", "RUN_FROZEN", "NO_PENDING_CONFLICT", "CONFLICT_NOT_PENDING",
    "RESOLUTION_CONFLICT",
})
_NATIVE_REVIEW_CONFLICT_DEFAULT_CODE = "OPINION_CONFLICT"


def _native_review_conflict_scope(request: Request) -> tuple[str, str, int]:
    """Parse the three query fields that name one member attempt's conflicts."""
    import re

    pairs = request.query_params.multi_items()
    params = dict(pairs)
    if len(pairs) != len(params) or params.keys() != _NATIVE_REVIEW_CONFLICT_QUERY:
        raise ValueError("Invalid opinion conflict query fields")
    run_id, member_id, raw_attempt = (params[key] for key in ("runId", "memberId", "attempt"))
    for value in (run_id, member_id):
        if re.fullmatch(_NATIVE_REVIEW_CONFLICT_ROUTE_ID, value) is None:
            raise ValueError("Invalid opinion conflict identifier")
    # Java compares one exact attempt, never a coerced or oversized value.
    if (len(raw_attempt) > len(str(_NATIVE_REVIEW_MAX_JAVA_INT))
            or re.fullmatch(r"[1-9][0-9]*", raw_attempt) is None
            or int(raw_attempt) > _NATIVE_REVIEW_MAX_JAVA_INT):
        raise ValueError("Invalid opinion conflict attempt")
    return run_id, member_id, int(raw_attempt)


def _parse_native_review_conflict_decision(raw: bytes) -> tuple[str, str, int, int, str, str, str]:
    """Accept only one exact resolution of the conflict revision the caller was shown."""
    import re

    from jiuwenswarm.server.runtime.session.contract_review_chat_source import _text
    from jiuwenswarm.server.runtime.session.contract_review_confirmation import _is_digest

    body = json.loads(raw.decode("utf-8"), object_pairs_hook=_confirmation_json_object)
    if not isinstance(body, dict) or body.keys() != _NATIVE_REVIEW_CONFLICT_FIELDS:
        raise ValueError("Invalid opinion conflict fields")
    run_id, member_id = body["runId"], body["memberId"]
    if any(not isinstance(value, str) or re.fullmatch(_NATIVE_REVIEW_CONFLICT_ROUTE_ID, value) is None
           for value in (run_id, member_id)):
        raise ValueError("Invalid opinion conflict identifier")
    attempt, expected_revision = body["attempt"], body["expectedRevision"]
    if any(type(value) is not int or not 1 <= value <= _NATIVE_REVIEW_MAX_JAVA_INT
           for value in (attempt, expected_revision)):
        raise ValueError("Invalid opinion conflict integer")
    digest, decision, reason = body["digest"], body["decision"], body["reason"]
    if not _is_digest(digest) or decision not in _NATIVE_REVIEW_CONFLICT_DECISIONS:
        raise ValueError("Invalid opinion conflict action")
    if not _text(reason, _NATIVE_REVIEW_CONFLICT_MAX_REASON) or "\x00" in reason:
        raise ValueError("Invalid opinion conflict reason")
    return run_id, member_id, attempt, expected_revision, digest, decision, reason


def _public_native_review_opinion_conflicts(
    body: dict[str, Any], run_id: str, member_id: str, attempt: int,
    roster: dict[str, tuple[str, str]],
) -> dict[str, Any]:
    """Check the signed conflict identity before publishing only its current opinions."""
    from jiuwenswarm.server.runtime.session.contract_review_confirmation import _is_digest

    if (body.get("runId") != run_id or body.get("memberId") != member_id
            or type(body.get("attempt")) is not int or body["attempt"] != attempt):
        raise ValueError("Native opinion conflicts do not match the requested run")
    current_revision = body.get("currentRevision")
    if type(current_revision) is not int or not 1 <= current_revision <= _NATIVE_REVIEW_MAX_JAVA_INT:
        raise ValueError("Invalid native opinion conflict revision")

    accepted = body.get("accepted")
    if accepted is not None:
        if not isinstance(accepted, dict):
            raise ValueError("Invalid native accepted opinion")
        revision = accepted.get("revision")
        if type(revision) is not int or not 1 <= revision <= current_revision:
            raise ValueError("Invalid native accepted opinion revision")
        accepted = _public_native_review_opinion(accepted, member_id, attempt, revision, roster)

    raw_conflicts = body.get("conflicts")
    if not isinstance(raw_conflicts, list) or len(raw_conflicts) > _NATIVE_REVIEW_CONFLICT_MAX_CONFLICTS:
        raise ValueError("Invalid native opinion conflicts")
    conflicts = []
    for row in raw_conflicts:
        if not isinstance(row, dict):
            raise ValueError("Invalid native opinion conflict")
        revision, digest = row.get("revision"), row.get("digest")
        if type(revision) is not int or not 1 <= revision <= current_revision or not _is_digest(digest):
            raise ValueError("Invalid native opinion conflict entry")
        # Keep Java's order: each entry stays the exact opinion this revision carried.
        conflicts.append({
            **_public_native_review_opinion(row, member_id, attempt, revision, roster), "digest": digest,
        })

    return {
        "runId": run_id, "memberId": member_id, "attempt": attempt, "currentRevision": current_revision,
        "accepted": accepted, "conflicts": conflicts,
    }


def _public_native_review_conflict_resolution(
    body: dict[str, Any], message_id: str, run_id: str, member_id: str, attempt: int,
    expected_revision: int, digest: str, decision: str,
) -> dict[str, Any]:
    """Keep only the fields that prove Java committed this exact resolution."""
    if (body.get("runId") != run_id or body.get("memberId") != member_id
            or type(body.get("attempt")) is not int or body["attempt"] != attempt):
        raise ValueError("Native opinion conflict resolution does not match the requested run")
    resolved = _native_review_report_fields(body, {
        "expectedRevision": int, "digest": str, "decision": str, "revision": int,
    })
    if (resolved["expectedRevision"], resolved["digest"], resolved["decision"]) != (
        expected_revision, digest, decision,
    ):
        raise ValueError("Native opinion conflict resolution does not match the request")
    # Adopt commits the next revision; restore re-commits the revision the caller was shown.
    expected_result_revision = expected_revision + 1 if decision == "adopt" else expected_revision
    if resolved["revision"] != expected_result_revision:
        raise ValueError("Native opinion conflict resolution does not match the committed revision")
    return {
        "messageId": message_id, "runId": run_id, "memberId": member_id, "attempt": attempt,
        "expectedRevision": expected_revision, "digest": digest, "decision": decision,
        "revision": resolved["revision"],
    }


async def _runtime_contract_review_opinion_conflicts(
    request: Request, agent_request: AgentRequest, message_id: str,
) -> JSONResponse:
    """Read or resolve one member attempt's opinion conflicts inside its original command."""
    import sqlite3
    from urllib.parse import urlencode

    from jiuwenswarm.enterprise.tenant.tenant_identity import bind_control_tenant
    from jiuwenswarm.server.runtime.session.contract_review_chat_source import recheck_native_source
    from jiuwenswarm.server.runtime.session.contract_review_commands import native_intake_binding
    from jiuwenswarm.server.runtime.session.contract_review_confirmation import _parse_confirmation

    def respond(payload: dict[str, Any], status: int = 200) -> JSONResponse:
        return _native_review_response(agent_request, payload, status)

    if not _trusted_contract_review_source(request, agent_request):
        return respond(_NATIVE_REVIEW_FORBIDDEN, 403)

    decision: tuple[str, str, int, int, str, str, str] | None = None
    if request.method == "POST":
        raw = await request.body()
        if len(raw) > _NATIVE_REVIEW_CONFLICT_MAX_BODY_BYTES:
            return respond({"code": "PAYLOAD_TOO_LARGE"}, 413)
        try:
            decision = _parse_native_review_conflict_decision(raw)
        except (ValueError, RecursionError):
            return respond({"code": "INVALID_REQUEST"}, 400)
        run_id, member_id, attempt = decision[:3]
    else:
        try:
            run_id, member_id, attempt = _native_review_conflict_scope(request)
        except ValueError:
            return respond({"code": "INVALID_REQUEST"}, 400)

    command = await _lookup_native_review_command(agent_request, message_id)
    if isinstance(command, JSONResponse):
        return command
    binding = native_intake_binding(command)
    if binding is None:
        return respond(_NATIVE_REVIEW_NOT_FOUND, 404)

    try:
        with bind_control_tenant(agent_request):
            # The current signed GET proves project access and the exact confirmed run/member.
            plan = _native_review_execution_body(await _request_native_review_plan(command, binding[2]))
            if isinstance(plan, int):
                return respond(_NATIVE_REVIEW_NOT_FOUND, 404) if plan == 404 else respond(
                    _NATIVE_REVIEW_UNAVAILABLE, 503)
            proof = _parse_confirmation(plan, command, binding)
            if proof is None or proof.run_id != run_id:
                return respond(_NATIVE_REVIEW_NOT_FOUND, 404)
            roster = {row["memberId"]: (row["specialty"], row["expert"]) for row in proof.members}
            if member_id not in roster:
                return respond(_NATIVE_REVIEW_NOT_FOUND, 404)

            source = urlencode({
                "hostInstance": command.host_id, "sessionId": command.session_id,
                "messageId": command.message_id,
            })
            path = (f"/runs/{run_id}/members/{member_id}/attempts/{attempt}"
                    f"/opinion-conflicts/native?{source}")
            # The source may have been archived or rebound while Java checked the plan.
            await recheck_native_source(command)
            if decision is None:
                outcome = _native_review_execution_body(await _request_native_review_api(command, path))
                if outcome == 404:
                    return respond(_NATIVE_REVIEW_NOT_FOUND, 404)
                if outcome == 400:
                    return respond({"code": "INVALID_REQUEST"}, 400)
                if isinstance(outcome, int):
                    return respond(_NATIVE_REVIEW_UNAVAILABLE, 503)
                view = _public_native_review_opinion_conflicts(outcome, run_id, member_id, attempt, roster)
                await recheck_native_source(command)
                return respond({"messageId": command.message_id, "runId": run_id, "view": view})

            _, _, _, expected_revision, digest, choice, reason = decision
            result = await _request_native_review_api(command, path, post_body={
                "expectedRevision": expected_revision, "digest": digest, "decision": choice, "reason": reason,
            })
            status = result if isinstance(result, int) else result.status_code
            if status == 403:
                code = _native_review_refusal_code(result)
                if code == "EXPERT_GRANT_REVOKED":
                    return respond({"code": code}, 403)
                return respond(_NATIVE_REVIEW_NOT_FOUND, 404)
            if status == 409:
                code = _native_review_refusal_code(result)
                if code not in _NATIVE_REVIEW_CONFLICT_CODES:
                    code = _NATIVE_REVIEW_CONFLICT_DEFAULT_CODE
                return respond({"code": code}, 409)
            outcome = _native_review_execution_body(result)
            if outcome == 404:
                return respond(_NATIVE_REVIEW_NOT_FOUND, 404)
            if outcome == 400:
                return respond({"code": "INVALID_REQUEST"}, 400)
            if isinstance(outcome, int):
                return respond(_NATIVE_REVIEW_UNAVAILABLE, 503)
            resolved = _public_native_review_conflict_resolution(
                outcome, command.message_id, run_id, member_id, attempt,
                expected_revision, digest, choice,
            )
            await recheck_native_source(command)
            return respond(resolved)
    except PermissionError:
        return respond(_NATIVE_REVIEW_NOT_FOUND, 404)
    except (OSError, sqlite3.Error, ValueError, RecursionError):
        return respond(_NATIVE_REVIEW_UNAVAILABLE, 503)


# PlanPatchEndpoint accepts at most 64 KiB and a positive Java int revision.
_NATIVE_REVIEW_EDIT_MAX_BYTES = 64 * 1024
# PlanRefreshEndpoint takes the same small bound; its body is two scalar fields.
_NATIVE_REVIEW_REFRESH_MAX_BYTES = 64 * 1024
_NATIVE_REVIEW_MAX_REV = 2_147_483_647


def _parse_native_review_edit(raw: bytes) -> tuple[str, int, bytes]:
    body = json.loads(raw.decode("utf-8"), object_pairs_hook=_confirmation_json_object)
    required = {"planId", "rev", "action", "specialty", "reason"}
    if not isinstance(body, dict) or body.keys() not in (required, required | {"expert"}):
        raise ValueError("Invalid plan edit fields")
    action, rev = body["action"], body["rev"]
    if (action not in ("choose", "add", "remove") or type(rev) is not int or not 1 <= rev <= _NATIVE_REVIEW_MAX_REV
            or (action == "choose" and "expert" not in body) or (action == "remove" and "expert" in body)):
        raise ValueError("Invalid plan edit action or revision")
    for key in body.keys() - {"rev", "action"}:
        value = body[key]
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Plan edit fields must be nonblank strings")
        value.encode("utf-8")
    plan_id = body.pop("planId")
    # Keep the exact reason text and send only the fields Java needs for the edit.
    return plan_id, rev, json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


async def _forward_native_review_plan_edit(
    command: Any, plan_id: str, edit: bytes,
) -> tuple[dict[str, Any], int] | None:
    result = await _request_native_review_plan(command, plan_id, edit=edit)
    status = result if isinstance(result, int) else result.status_code
    if status == 200:
        return None
    if status == 403:
        return {"code": "FORBIDDEN"}, 403
    if status == 404:
        return _NATIVE_REVIEW_NOT_FOUND, 404
    if status == 400:
        return {"code": "INVALID_REQUEST"}, 400
    if status == 413:
        return {"code": "PAYLOAD_TOO_LARGE"}, 413
    if status == 422:
        return {"code": "INVALID_EDIT"}, 422
    if status == 409:
        try:
            body = result.json()
        except (ValueError, RecursionError):
            body = None
        code = body.get("code") if isinstance(body, dict) else None
        if code not in ("REVISION_CONFLICT", "PLAN_CONFIRMED", "PLAN_INTAKE_MISMATCH"):
            code = "EDIT_CONFLICT"
        return {"code": code}, 409
    return _NATIVE_REVIEW_UNAVAILABLE, 503


def _parse_native_review_refresh(raw: bytes) -> tuple[str, int]:
    """Accept only the plan identity the caller holds and the revision it still shows."""
    body = json.loads(raw.decode("utf-8"), object_pairs_hook=_confirmation_json_object)
    if not isinstance(body, dict) or body.keys() != {"planId", "rev"}:
        raise ValueError("Invalid plan refresh fields")
    plan_id, expected_rev = body["planId"], body["rev"]
    # Java builds the successor from this revision, so one int of headroom stays free.
    if (not isinstance(plan_id, str) or not plan_id.strip()
            or type(expected_rev) is not int or not 1 <= expected_rev < _NATIVE_REVIEW_MAX_JAVA_INT):
        raise ValueError("Invalid plan refresh identity or revision")
    plan_id.encode("utf-8")
    return plan_id, expected_rev


def _native_review_plan_digest(plan: Any) -> bool:
    """Check the canonical digest with the same rule as the plan read."""
    digest = plan.get("digest") if isinstance(plan, dict) else None
    if not isinstance(digest, str) or len(digest) != 64:
        return False
    return all(char in "0123456789abcdef" for char in digest)


def _native_review_refusal_code(result: Any) -> str | None:
    """Read only the machine-readable refusal code; Java detail text never travels."""
    try:
        body = result.json()
    except (ValueError, RecursionError, AttributeError):
        return None
    code = body.get("code") if isinstance(body, dict) else None
    return code if isinstance(code, str) else None


async def _refresh_native_review_plan(
    agent_request: AgentRequest, command: Any, requested_plan: str, expected_rev: int,
) -> JSONResponse:
    """Rebuild one plan upstream and read back only its strictly newer canonical revision."""
    from jiuwenswarm.enterprise.tenant.tenant_identity import bind_control_tenant
    from jiuwenswarm.server.runtime.session.contract_review_chat_source import recheck_native_source
    from jiuwenswarm.server.runtime.session.contract_review_commands import native_intake_binding

    def respond(payload: dict[str, Any], status: int = 200) -> JSONResponse:
        return _native_review_response(agent_request, payload, status)

    binding = native_intake_binding(command)
    if binding is None:
        return respond({"code": "PLAN_NOT_READY"}, 409)
    _, intake, plan_id, receipt_rev = binding
    if requested_plan != plan_id:
        return respond(_NATIVE_REVIEW_NOT_FOUND, 404)
    # A caller below its own receipt holds nothing Java may rebuild from.
    if expected_rev < receipt_rev:
        return respond({"code": "REVISION_CONFLICT"}, 409)

    try:
        with bind_control_tenant(agent_request):
            # The source can be archived or rebound before Java writes anything.
            await recheck_native_source(command)
            result = await _request_native_review_plan(command, plan_id, refresh=expected_rev)
            status = result if isinstance(result, int) else result.status_code
            if status in (401, 403, 404):
                return respond(_NATIVE_REVIEW_NOT_FOUND, 404)
            if status == 400:
                return respond({"code": "INVALID_REQUEST"}, 400)
            if status == 409 and _native_review_refusal_code(result) != "REVISION_CONFLICT":
                # Only the exact stale-revision refusal is recoverable; keep the rest opaque.
                return respond({"code": "REFRESH_CONFLICT"}, 409)
            if status not in (200, 201, 409):
                return respond(_NATIVE_REVIEW_UNAVAILABLE, 503)

            # A 409 also covers a committed refresh whose acknowledgement was lost.
            latest = await _request_native_review_plan(command, plan_id)
            read_status = latest if isinstance(latest, int) else latest.status_code
            if read_status in (401, 403, 404):
                return respond(_NATIVE_REVIEW_NOT_FOUND, 404)
            if read_status != 200:
                return respond(_NATIVE_REVIEW_UNAVAILABLE, 503)
            plan = json.loads(latest.content, object_pairs_hook=_confirmation_json_object)
            current = _native_review_receipt_plan(plan)
            if (current is None or current[0] != plan_id or current[1] <= expected_rev
                    or plan.get("intakeId") != intake or not _native_review_plan_digest(plan)):
                # Never guess a successor: an unmoved or foreign plan stays a conflict.
                return respond({"code": "REVISION_CONFLICT"}, 409)
            await recheck_native_source(command)
        # The confirmation proof is host-only; the caller sees the allowlisted plan.
        plan.pop("confirmation", None)
        return respond({"messageId": command.message_id, "status": "plan_ready", "plan": plan})
    except PermissionError:
        return respond(_NATIVE_REVIEW_NOT_FOUND, 404)
    except (OSError, ValueError, RecursionError):
        return respond(_NATIVE_REVIEW_UNAVAILABLE, 503)


async def _runtime_contract_review_plan(
    request: Request, agent_request: AgentRequest, message_id: str,
) -> JSONResponse:
    from jiuwenswarm.enterprise.tenant.tenant_identity import bind_control_tenant
    from jiuwenswarm.server.runtime.session.contract_review_chat_source import recheck_native_source

    def respond(payload: dict[str, Any], status: int = 200) -> JSONResponse:
        return _native_review_response(agent_request, payload, status)

    if not _trusted_contract_review_source(request, agent_request):
        return respond(_NATIVE_REVIEW_FORBIDDEN, 403)

    edit = refresh = None
    if request.method == "PATCH":
        raw = await request.body()
        if len(raw) > _NATIVE_REVIEW_EDIT_MAX_BYTES:
            return respond({"code": "PAYLOAD_TOO_LARGE"}, 413)
        try:
            edit = _parse_native_review_edit(raw)
        except (ValueError, RecursionError):
            return respond({"code": "INVALID_REQUEST"}, 400)
    elif request.method == "POST":
        raw = await request.body()
        if len(raw) > _NATIVE_REVIEW_REFRESH_MAX_BYTES:
            return respond({"code": "PAYLOAD_TOO_LARGE"}, 413)
        try:
            refresh = _parse_native_review_refresh(raw)
        except (ValueError, RecursionError):
            return respond({"code": "INVALID_REQUEST"}, 400)

    command = await _lookup_native_review_command(agent_request, message_id)
    if isinstance(command, JSONResponse):
        return command
    if command.branch != "intake":
        return respond(_NATIVE_REVIEW_NOT_FOUND, 404)
    if refresh is not None:
        return await _refresh_native_review_plan(agent_request, command, *refresh)
    binding = _native_review_receipt_plan(command.receipt)
    if binding is None:
        return respond({"code": "PLAN_NOT_READY"}, 409)
    plan_id, min_rev = binding
    if edit is not None and edit[0] != plan_id:
        return respond(_NATIVE_REVIEW_NOT_FOUND, 404)

    try:
        with bind_control_tenant(agent_request):
            if edit is not None:
                _, expected_rev, body = edit
                rejection = await _forward_native_review_plan_edit(command, plan_id, body)
                if rejection is not None:
                    return respond(*rejection)
                min_rev = max(min_rev, expected_rev + 1)

            # The PATCH response is not the canonical view (e.g. intake and run metadata).
            result = await _request_native_review_plan(command, plan_id)
            status = result if isinstance(result, int) else result.status_code
            if status in (403, 404):
                return respond(_NATIVE_REVIEW_NOT_FOUND, 404)
            if status != 200:
                return respond(_NATIVE_REVIEW_UNAVAILABLE, 503)
            plan = json.loads(result.content, object_pairs_hook=_confirmation_json_object)
            current = _native_review_receipt_plan(plan)
            if current is None or current[0] != plan_id or not min_rev <= current[1] <= _NATIVE_REVIEW_MAX_REV:
                return respond(_NATIVE_REVIEW_UNAVAILABLE, 503)
            if not _native_review_plan_digest(plan):
                return respond(_NATIVE_REVIEW_UNAVAILABLE, 503)
            await recheck_native_source(command)
        # The confirmation proof is host-only; the snapshot publishes its allowlisted projection.
        plan.pop("confirmation", None)
        return respond({"messageId": command.message_id, "status": "plan_ready", "plan": plan})
    except PermissionError:
        return respond(_NATIVE_REVIEW_NOT_FOUND, 404)
    except (OSError, ValueError, RecursionError):
        return respond(_NATIVE_REVIEW_UNAVAILABLE, 503)


async def _verify_native_review_plan(command, plan_id: str, rev: int) -> int:
    result = await _request_native_review_plan(command, plan_id, rev)
    if isinstance(result, int):
        return result
    if result.status_code in (403, 404):
        return 404
    return 200 if result.status_code == 200 else 503


_NATIVE_REVIEW_NOT_FOUND = {"code": "NOT_FOUND", "message": "Contract review command not found"}
_NATIVE_REVIEW_UNAVAILABLE = {"code": "CONTRACT_REVIEW_UNAVAILABLE"}
_NATIVE_REVIEW_FORBIDDEN = {"code": "FORBIDDEN", "message": "Untrusted contract review source"}


def _native_review_response(
    agent_request: AgentRequest, payload: dict[str, Any], status: int = 200,
) -> JSONResponse:
    return JSONResponse(_client_json({
        "request_id": agent_request.request_id,
        "ok": 200 <= status < 300,
        "payload": payload,
    }), status_code=status, headers={"Cache-Control": "no-store"})


async def _lookup_native_review_command(agent_request: AgentRequest, message_id: str):
    import os
    import sqlite3

    from jiuwenswarm.common import utils
    from jiuwenswarm.enterprise.tenant.tenant_identity import bind_control_tenant
    from jiuwenswarm.server.runtime.session.contract_review_chat_source import recheck_native_source
    from jiuwenswarm.server.runtime.session.contract_review_commands import ContractReviewCommandStore

    host_id = os.environ.get("REVIEW_NATIVE_HOST_ID", "").strip()
    if not host_id:
        return _native_review_response(agent_request, {"code": "CONTRACT_REVIEW_DISABLED"}, 503)

    if not agent_request.session_id:
        return _native_review_response(agent_request, _NATIVE_REVIEW_NOT_FOUND, 404)

    def read_command():
        return ContractReviewCommandStore.read_scoped(
            utils.get_agent_sessions_dir().parent / "contract_review_commands.sqlite",
            host_id=host_id, actor_id=agent_request.user_id, session_id=agent_request.session_id,
            message_id=message_id,
        )

    try:
        with bind_control_tenant(agent_request):
            command = await asyncio.to_thread(read_command)
            if command is None:
                return _native_review_response(agent_request, _NATIVE_REVIEW_NOT_FOUND, 404)
            await recheck_native_source(command)
    except PermissionError:
        return _native_review_response(agent_request, _NATIVE_REVIEW_NOT_FOUND, 404)
    except (OSError, sqlite3.Error, ValueError):
        return _native_review_response(agent_request, _NATIVE_REVIEW_UNAVAILABLE, 503)
    return command


def _native_review_receipt_plan(receipt: object) -> tuple[str, int] | None:
    if isinstance(receipt, dict) and "code" not in receipt:
        plan_id, rev = receipt.get("planId"), receipt.get("rev")
        if isinstance(plan_id, str) and plan_id.strip() and type(rev) is int and rev > 0:
            return plan_id, rev
    return None


async def _verify_native_supplement_receipt(command: Any) -> dict[str, str] | int:
    """Re-read the committed receipt under the original command's source scope."""
    from urllib.parse import urlencode

    import httpx

    from jiuwenswarm.server.runtime.session.contract_review_chat_source import recheck_native_source
    from jiuwenswarm.server.runtime.session.contract_review_intake_runner import _segment
    from jiuwenswarm.server.runtime.session.contract_review_supplement_runner import _Supplement, _receipt

    try:
        supplement = _Supplement.parse(command)
        request = supplement.request
        query = urlencode({"attempt": request.attempt, "requestId": request.request_id})
        path = f"/members/{_segment(request.member_id)}/supplements/receipts/{_segment(command.message_id)}?{query}"
        result = await _request_native_review_api(command, path)
        status = result if isinstance(result, int) else result.status_code
        if status in (401, 403, 404):
            return 404
        if isinstance(result, int) or status != 200:
            return 503
        current = _receipt(result, supplement.usage, from_lookup=True)
        stored = command.receipt
        if current != stored:
            # A decision advances the original pending receipt without changing its submission.
            if (supplement.usage != "pending" or not isinstance(stored, dict)
                    or stored.get("submissionId") != current["submissionId"]
                    or stored.get("usageDecision") != "pending"
                    or current["usageDecision"] not in ("attachment", "revision")):
                return 503
        await recheck_native_source(command)
    except PermissionError:
        return 404
    except (OSError, httpx.HTTPError, ValueError, RecursionError):
        return 503
    return {"submissionId": current["submissionId"], "usageDecision": current["usageDecision"]}


async def _runtime_contract_review_receipt(
    request: Request, agent_request: AgentRequest, message_id: str,
) -> JSONResponse:
    from jiuwenswarm.enterprise.tenant.tenant_identity import bind_control_tenant

    def respond(payload: dict[str, Any], status: int = 200) -> JSONResponse:
        return _native_review_response(agent_request, payload, status)

    if not _trusted_contract_review_source(request, agent_request):
        return respond(_NATIVE_REVIEW_FORBIDDEN, 403)

    command = await _lookup_native_review_command(agent_request, message_id)
    if isinstance(command, JSONResponse):
        return command

    payload = {"messageId": command.message_id}
    receipt = command.receipt
    if receipt is None:
        return respond({**payload, "status": "pending"})
    code = receipt.get("code") if isinstance(receipt, dict) else None
    if command.branch == "supplement" and not isinstance(code, str):
        from jiuwenswarm.common import utils
        from jiuwenswarm.server.runtime.session.contract_review_commands import ContractReviewCommandStore

        queue = utils.get_agent_sessions_dir().parent / "contract_review_commands.sqlite"
        ownership = await asyncio.to_thread(ContractReviewCommandStore.route_of, queue, command.message_id)
        if ownership is not None and ownership[0] == "HUB":
            return respond({**payload, "status": "supplement_received", "supplement": {
                "submissionId": receipt.get("submissionId"), "usageDecision": receipt.get("usageDecision"),
            }})
        with bind_control_tenant(agent_request):
            supplement = await _verify_native_supplement_receipt(command)
        if supplement == 404:
            return respond(_NATIVE_REVIEW_NOT_FOUND, 404)
        if isinstance(supplement, int):
            return respond(_NATIVE_REVIEW_UNAVAILABLE, 503)
        return respond({**payload, "status": "supplement_received", "supplement": supplement})

    plan = _native_review_receipt_plan(receipt)
    if plan is not None:
        plan_id, rev = plan
        try:
            with bind_control_tenant(agent_request):
                verified = await _verify_native_review_plan(command, plan_id, rev)
        except PermissionError:
            verified = 404
        except (OSError, ValueError):
            verified = 503
        if verified == 404:
            return respond(_NATIVE_REVIEW_NOT_FOUND, 404)
        if verified != 200:
            return respond(_NATIVE_REVIEW_UNAVAILABLE, 503)
        return respond({**payload, "status": "plan_ready", "plan": receipt})
    safe_codes = ("FORBIDDEN", "PDF_PAGE_NO_TEXT", "UPSTREAM_REJECTED")
    if command.branch == "supplement":
        safe_codes += ("SUPPLEMENT_STALE",)
    if code not in safe_codes:
        code = "UPSTREAM_REJECTED"
    error = {"code": code}
    if code == "PDF_PAGE_NO_TEXT":
        page = receipt.get("page")
        if type(page) is int and 1 <= page <= 2_147_483_647:
            error["page"] = page
    return respond({**payload, "status": "failed", "error": error})


def _confirmation_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    body = dict(pairs)
    if len(body) != len(pairs):
        raise ValueError("Duplicate confirmation field")
    return body


async def _runtime_contract_review_supplement_decision(
    request: Request, agent_request: AgentRequest, message_id: str,
) -> JSONResponse:
    import re
    import sqlite3

    from jiuwenswarm.common import utils
    from jiuwenswarm.enterprise.tenant.tenant_identity import bind_control_tenant
    from jiuwenswarm.server.runtime.session.contract_review_chat_source import _text, recheck_native_source
    from jiuwenswarm.server.runtime.session.contract_review_commands import ContractReviewCommandStore, native_intake_binding
    from jiuwenswarm.server.runtime.session.contract_review_confirmation import _parse_confirmation
    from jiuwenswarm.server.runtime.session.contract_review_intake_runner import _segment

    def respond(payload: dict[str, Any], status: int = 200) -> JSONResponse:
        return _native_review_response(agent_request, payload, status)

    if not _trusted_contract_review_source(request, agent_request):
        return respond(_NATIVE_REVIEW_FORBIDDEN, 403)
    raw = await request.body()
    try:
        body = json.loads(raw, object_pairs_hook=_confirmation_json_object) if len(raw) <= 64 * 1024 else None
    except (ValueError, RecursionError):
        body = None
    if not isinstance(body, dict) or body.keys() != {"cardId", "usageDecision", "reason"}:
        return respond({"code": "INVALID_REQUEST"}, 400)
    card_id, usage, reason = body["cardId"], body["usageDecision"], body["reason"]
    if not isinstance(card_id, str) or usage not in ("attachment", "revision") or not _text(reason, 4096):
        return respond({"code": "INVALID_REQUEST"}, 400)
    if not re.fullmatch(r"supplement-decision-[0-9a-f]{64}", card_id):
        return respond(_NATIVE_REVIEW_NOT_FOUND, 404)

    command = await _lookup_native_review_command(agent_request, message_id)
    if isinstance(command, JSONResponse):
        return command
    binding = native_intake_binding(command)
    if binding is None:
        return respond(_NATIVE_REVIEW_NOT_FOUND, 404)
    _, _, plan_id, _ = binding

    try:
        with bind_control_tenant(agent_request):
            queue = utils.get_agent_sessions_dir().parent / "contract_review_commands.sqlite"
            stored = await asyncio.to_thread(
                ContractReviewCommandStore.read_native_supplement_decision, queue, command, card_id,
            )
            if stored is None:
                return respond(_NATIVE_REVIEW_NOT_FOUND, 404)
            decision, run_id, plan_rev, member = stored
            plan = _native_review_execution_body(await _request_native_review_plan(command, plan_id))
            if isinstance(plan, int):
                return respond(_NATIVE_REVIEW_NOT_FOUND, 404) if plan == 404 else respond(_NATIVE_REVIEW_UNAVAILABLE, 503)
            proof = _parse_confirmation(plan, command, binding)
            if proof is None or (proof.run_id, proof.plan_rev) != (run_id, plan_rev) or member not in proof.members:
                return respond(_NATIVE_REVIEW_NOT_FOUND, 404)
            if proof.supplement_decisions is None:
                return respond(_NATIVE_REVIEW_UNAVAILABLE, 503)
            for current in proof.supplement_decisions:
                if (current.member_id, current.attempt, current.submission_id) == (
                    decision.member_id, decision.attempt, decision.submission_id,
                ) and current != decision:
                    return respond(_NATIVE_REVIEW_NOT_FOUND, 404)

            # The card may no longer be actionable. Java decides whether this occurrence
            # is stale or an idempotent replay; never substitute another occurrence.
            path = f"/members/{_segment(decision.member_id)}/supplements/{_segment(decision.submission_id)}/decision"
            result = await _request_native_review_api(command, path, post_body={
                "attempt": decision.attempt, "usageDecision": usage, "reason": reason,
            })
            await recheck_native_source(command)
            status = result if isinstance(result, int) else result.status_code
            if status == 409:
                try:
                    conflict = result.json() if not isinstance(result, int) else None
                except (ValueError, RecursionError):
                    conflict = None
                code = "SUPPLEMENT_DECISION_CONFLICT"
                if isinstance(conflict, dict) and conflict.get("code") == "SUBMISSION_ALREADY_DECIDED":
                    code = "SUBMISSION_ALREADY_DECIDED"
                return respond({"code": code}, 409)
            receipt = _native_review_execution_body(result)
            if receipt == 404:
                return respond(_NATIVE_REVIEW_NOT_FOUND, 404)
            if receipt == 400:
                return respond({"code": "INVALID_REQUEST"}, 400)
            if (not isinstance(receipt, dict) or receipt.get("submissionId") != decision.submission_id
                    or receipt.get("usageDecision") != usage):
                return respond(_NATIVE_REVIEW_UNAVAILABLE, 503)
            payload: dict[str, Any] = {
                "messageId": command.message_id, "cardId": card_id, "submissionId": decision.submission_id,
                "usageDecision": usage,
            }
            if usage == "revision":
                body_version, run_frozen = receipt.get("bodyVersion"), receipt.get("runFrozen")
                if (
                    not isinstance(body_version, str) or not re.fullmatch(r"V[1-9][0-9]{0,9}", body_version)
                    or int(body_version[1:]) > _NATIVE_REVIEW_MAX_JAVA_INT or type(run_frozen) is not bool
                ):
                    return respond(_NATIVE_REVIEW_UNAVAILABLE, 503)
                payload["bodyVersion"] = body_version
                payload["runFrozen"] = run_frozen
            return respond(payload)
    except PermissionError:
        return respond(_NATIVE_REVIEW_NOT_FOUND, 404)
    except (OSError, sqlite3.Error, ValueError, RecursionError):
        return respond(_NATIVE_REVIEW_UNAVAILABLE, 503)


async def _runtime_contract_review_confirm(
    request: Request, agent_request: AgentRequest, message_id: str,
) -> JSONResponse:
    from jiuwenswarm.enterprise.tenant.tenant_identity import bind_control_tenant

    def respond(payload: dict[str, Any], status: int) -> JSONResponse:
        return _native_review_response(agent_request, payload, status)

    if not _trusted_contract_review_source(request, agent_request):
        return respond(_NATIVE_REVIEW_FORBIDDEN, 403)

    try:
        body = json.loads(await request.body(), object_pairs_hook=_confirmation_json_object)
    except (ValueError, RecursionError):
        body = None
    if not isinstance(body, dict) or body.keys() != {"planId", "rev", "digest"}:
        return respond({"code": "INVALID_REQUEST"}, 400)
    plan_id, shown_rev, shown_digest = body["planId"], body["rev"], body["digest"]
    if (not isinstance(plan_id, str) or not plan_id.strip()
            or type(shown_rev) is not int or not 1 <= shown_rev <= 2_147_483_647
            or not isinstance(shown_digest, str) or len(shown_digest) != 64
            or any(char not in "0123456789abcdef" for char in shown_digest)):
        return respond({"code": "INVALID_REQUEST"}, 400)

    command = await _lookup_native_review_command(agent_request, message_id)
    if isinstance(command, JSONResponse):
        return command
    if command.branch != "intake":
        return respond(_NATIVE_REVIEW_NOT_FOUND, 404)
    plan = _native_review_receipt_plan(command.receipt)
    if plan is None:
        return respond({"code": "PLAN_NOT_READY"}, 409)
    if plan[0] != plan_id:
        return respond(_NATIVE_REVIEW_NOT_FOUND, 404)

    # Java compares the exact revision and digest shown to the caller.
    try:
        with bind_control_tenant(agent_request):
            payload, status = await _forward_native_review_confirmation(command, plan_id, shown_rev, shown_digest)
    except PermissionError:
        return respond(_NATIVE_REVIEW_NOT_FOUND, 404)
    except (OSError, ValueError):
        return respond(_NATIVE_REVIEW_UNAVAILABLE, 503)
    return respond(payload, status)


async def _forward_native_review_confirmation(
    command: Any, plan_id: str, shown_rev: int, shown_digest: str,
) -> tuple[dict[str, Any], int]:
    result = await _request_native_review_plan(command, plan_id, shown_rev, digest=shown_digest)
    status = result if isinstance(result, int) else result.status_code
    if status == 404:
        return _NATIVE_REVIEW_NOT_FOUND, 404
    if status == 422:
        return {"code": "INVALID_CONFIRMATION"}, 422
    if status not in (200, 201, 403, 409):
        return _NATIVE_REVIEW_UNAVAILABLE, 503

    try:
        body = result.json()
    except (ValueError, RecursionError):
        body = None
    if status == 403:
        if isinstance(body, dict) and body.get("code") == "EXPERT_GRANT_REVOKED":
            return {"code": "EXPERT_GRANT_REVOKED"}, 403
        return _NATIVE_REVIEW_NOT_FOUND, 404
    if not isinstance(body, dict):
        return _NATIVE_REVIEW_UNAVAILABLE, 503
    if status == 409:
        code = body.get("code")
        if code not in ("REVISION_CONFLICT", "SELECTION_STALE", "PLAN_CONFIRMED", "MATERIAL_CONFLICT"):
            code = "CONFIRMATION_CONFLICT"
        return {"code": code}, 409

    run_id, member_ids, replay = body.get("runId"), body.get("memberIds"), body.get("replay")
    if (not isinstance(run_id, str) or not run_id.strip()
            or not isinstance(member_ids, list) or not member_ids
            or any(not isinstance(member_id, str) or not member_id.strip() for member_id in member_ids)
            or type(replay) is not bool or replay != (status == 200)):
        return _NATIVE_REVIEW_UNAVAILABLE, 503
    return {"runId": run_id, "memberIds": member_ids, "replay": replay, "messageId": command.message_id}, status


async def _runtime_contract_review(
    request: Request, agent_request: AgentRequest, sink: SSESink | UnaryHTTPSink,
) -> JSONResponse | StreamingResponse:
    """Admit explicit reviews without invoking the ordinary chat runtime."""
    import os
    import sqlite3

    def fail(status: int, code: str, message: str) -> JSONResponse:
        return JSONResponse(_client_json({
            "request_id": agent_request.request_id,
            "ok": False,
            "payload": {"code": code, "message": message},
        }), status_code=status)

    if not _trusted_contract_review_source(request, agent_request):
        return fail(403, "FORBIDDEN", "Untrusted contract review source")

    host_id = os.environ.get("REVIEW_NATIVE_HOST_ID", "").strip()
    if not host_id:
        return fail(503, "CONTRACT_REVIEW_DISABLED", "Native contract review is not enabled")
    if isinstance(sink, UnaryHTTPSink) and agent_request.params.get("is_stream"):
        return fail(400, "UNSUPPORTED", "Streaming contract review submissions are unsupported")

    from jiuwenswarm.common import utils
    from jiuwenswarm.enterprise.tenant.tenant_identity import bind_control_tenant
    from jiuwenswarm.server.runtime.session.contract_review_chat_source import admit_native_chat
    from jiuwenswarm.server.runtime.session.contract_review_commands import (
        ContractReviewCommandStore,
        RouteConflict,
        SubmissionConflict,
    )
    from jiuwenswarm.server.runtime.attachments.contract_review_upload import UploadNotReady
    from jiuwenswarm.server.runtime.session.session_metadata import get_session_metadata

    def open_store() -> ContractReviewCommandStore:
        return ContractReviewCommandStore(utils.get_agent_sessions_dir().parent / "contract_review_commands.sqlite")

    try:
        with bind_control_tenant(agent_request):
            store = await asyncio.to_thread(open_store)
            command = await admit_native_chat(
                agent_request, store, host_id,
                lambda session_id: get_session_metadata(session_id, cache_bust=True, enable_writeback=False),
            )
    except PermissionError:
        return fail(403, "FORBIDDEN", "Contract review source unavailable")
    except UploadNotReady:
        return _native_review_response(agent_request, {"code": "UPLOAD_NOT_READY"}, 409)
    except RouteConflict:
        return fail(409, "ROUTE_CONFLICT", "Submission key belongs to a different review route")
    except SubmissionConflict:
        return fail(409, "SUBMISSION_CONFLICT", "Submission key already binds different input")
    except ValueError:
        return fail(400, "INVALID_REQUEST", "Invalid contract review submission")
    except (OSError, sqlite3.Error):
        return fail(503, "CONTRACT_REVIEW_UNAVAILABLE", "Unable to record contract review submission")
    if command is None:
        return fail(400, "INVALID_REQUEST", "Invalid contract review submission")
    payload = {"messageId": command.message_id, "status": "accepted"}
    if isinstance(sink, SSESink):
        from jiuwenswarm.common.schema.agent import AgentResponse

        await sink.send_response(AgentResponse(
            request_id=agent_request.request_id,
            channel_id=agent_request.channel_id,
            ok=True,
            payload=payload,
        ))
        return StreamingResponse(sink.frames(), media_type="text/event-stream")
    return JSONResponse(_client_json({
        "request_id": agent_request.request_id,
        "ok": True,
        "payload": payload,
    }), status_code=202)


def _stream_response(ctx: RequestContext, handler) -> StreamingResponse:
    async def _frames():
        task = asyncio.create_task(invoke_stream(ctx, handler))
        try:
            async for frame in ctx.sink.frames():
                yield frame
        finally:
            await _stop_background_chat(task)

    return StreamingResponse(_frames(), media_type="text/event-stream")


async def _event_frames(request: Request):
    """Gateway 长连接：先报 push_ready，再转发本进程推送。

    runtime 模式下 Gateway 没有 WebSocket。cron / 主动推走 ``http_hub``；
    企业版团队直播另走 ``fanout``。两条队列都挂上，谁先到谁先发。
    """
    from jiuwenswarm.enterprise.edition import is_enterprise
    from jiuwenswarm.server.gateway_push.http_hub import get_http_push_hub

    hub = get_http_push_hub()
    hub_queue = hub.subscribe()
    team_queue = None
    if is_enterprise():
        from jiuwenswarm.enterprise.team.push_fanout import attach

        team_queue = attach()
    try:
        yield _sse_frame({"event_type": "gateway.push_ready"})
        while True:
            if await request.is_disconnected():
                break
            waiters = [asyncio.create_task(hub_queue.get())]
            if team_queue is not None:
                waiters.append(asyncio.create_task(team_queue.get()))
            done, pending = await asyncio.wait(
                waiters, timeout=15.0, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            if not done:
                yield ": keepalive\n\n"
                continue
            for task in done:
                try:
                    item = task.result()
                except Exception:
                    logger.exception("[SessionLive] push queue read failed")
                    continue
                if isinstance(item, dict):
                    yield _sse_frame(item)
    finally:
        hub.unsubscribe(hub_queue)
        if team_queue is not None:
            from jiuwenswarm.enterprise.team.push_fanout import detach

            detach(team_queue)


def _sse_frame(payload: dict[str, Any]) -> str:
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


def _wants_stream(request: Request) -> bool:
    accept = request.headers.get("accept") or ""
    return "text/event-stream" in accept


def _header(request: Request, name: str, default: str) -> str:
    text = str(request.headers.get(name) or "").strip()
    return text or default


def _default_request_id() -> str:
    """缺省 request_id 一次一个：同会话并发聊天不再登记同一条 push 路由。"""
    return f"http-{uuid.uuid4().hex[:12]}"


def _client_json(body: dict[str, Any]) -> dict[str, Any]:
    """收成 runtime 客户端认识的 ``{ok, data, error}``。"""
    ok = bool(body.get("ok"))
    result: dict[str, Any] = {"request_id": body.get("request_id"), "ok": ok}
    if body.get("metadata") is not None:
        result["metadata"] = body.get("metadata")
    if ok:
        payload = body.get("payload")
        result["data"] = payload if isinstance(payload, dict) else {"content": payload}
        return result
    payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}
    result["error"] = {
        "code": payload.get("code") or "ERROR",
        "message": str(payload.get("error") or payload.get("message") or ""),
        "details": payload,
    }
    return result


def _rebuild_identity_from_headers(request: Request) -> tuple[str, dict[str, Any] | None]:
    """从 Gateway 透传的 ``X-*`` 头重建 ``user_id`` 和 ``metadata``。

    Gateway 的 REST 正文只有业务参数。身份在头里：``X-User-Id``、路由三维、
    企业租户三字段，以及内部扩展头。定时任务字段与 WebSocket 对齐重建：
    ``X-Cron-Targets`` → ``metadata["targets"]``，``X-Cron-Meta`` →
    ``metadata["cron"]``（个人版 WS 路径由整份 ``channel_context`` 直接作为
    metadata，HTTP 用头补齐同一字段）。企业版的专家包名单在
    ``X-Jiuwenswarm-Expert-Packages``。没有 ``X-User-Id`` 时 ``user_id`` 为空，
    表示这次请求按匿名处理，和 WebSocket 入口缺省身份时一样。

    平台展示身份（``agent_id`` / 模板 id）由 Gateway 经
    ``X-Agent-Identity-Id`` / ``X-Runtime-Template-Id`` /
    ``X-Agent-Template-Id`` 透传，这里重建为 ``metadata.agent_identity``，
    供租户作用域写入工作区留痕。``agent_name`` 不经 HTTP 头透传（Gateway
    为避免非 ASCII 头失败仅保留在自身 metadata），展示名走 WS query 等
    路径；它与路由层 ``X-Agent-Id`` 是两个概念。
    """
    from agent_gateway.common.request_identity import apply_agent_identity_metadata
    from jiuwenswarm.common.request_identity import (
        apply_routing_metadata,
        normalize_routing_identity,
    )

    identity = normalize_routing_identity(
        {
            "user_id": _header(request, "x-user-id", ""),
            "group_id": _header(request, "x-group-id", ""),
            "bot_id": _header(request, "x-bot-id", ""),
            "gateway_id": _header(request, "x-gateway-id", ""),
        }
    )
    metadata: dict[str, Any] = apply_routing_metadata(None, identity) if identity else {}
    for field, header_name in (
        ("service_id", "x-service-id"),
        ("agent_id", "x-agent-id"),
        ("workspace_key", "x-workspace-key"),
    ):
        value = _header(request, header_name, "")
        if value:
            metadata[field] = value
    cron_targets = _header(request, "x-cron-targets", "")
    if cron_targets:
        metadata["targets"] = cron_targets
    cron_meta_raw = _header(request, "x-cron-meta", "")
    if cron_meta_raw:
        try:
            cron_meta = json.loads(cron_meta_raw)
        except json.JSONDecodeError:
            logger.warning(
                "[AgentHTTPServer] X-Cron-Meta is invalid JSON; ignored"
            )
        else:
            if isinstance(cron_meta, dict) and cron_meta:
                metadata["cron"] = cron_meta
    metadata = apply_agent_identity_metadata(
        metadata,
        {
            "agent_id": _header(request, "x-agent-identity-id", ""),
            "runtime_template_id": _header(request, "x-runtime-template-id", ""),
            "agent_template_id": _header(request, "x-agent-template-id", ""),
        },
    )
    from jiuwenswarm.common.request_ext import (
        INTERNAL_HEADER_NAME,
        RequestExtCodecError,
        decode_internal_header,
    )

    encoded_ext = request.headers.get(INTERNAL_HEADER_NAME)
    if encoded_ext:
        try:
            ext = decode_internal_header(encoded_ext)
        except RequestExtCodecError as exc:
            logger.warning(
                "[AgentHTTPServer] request ext header is invalid; ignored: %s",
                exc,
            )
        else:
            if ext:
                metadata[METADATA_KEY] = ext
    from jiuwenswarm.enterprise.edition import is_enterprise

    if is_enterprise():
        from jiuwenswarm.common.schema.expert_packages import (
            HEADER_NAME,
            METADATA_KEY as GRANT_METADATA_KEY,
            decode_expert_packages_header,
        )

        metadata[GRANT_METADATA_KEY] = decode_expert_packages_header(
            request.headers.get(HEADER_NAME)
        )
    user_id = str(identity.get("user_id") or "").strip()
    return user_id, metadata or None


def _context_from_runtime(
    app_services: AppServices,
    request: Request,
    body: dict[str, Any],
    *,
    req_method: ReqMethod,
    sink: Any,
    is_stream: bool,
) -> RequestContext:
    session_id = _header(request, "x-session-id", "")
    if not session_id:
        session_id = str(body.get("session_id") or "").strip()
    user_id, metadata = _rebuild_identity_from_headers(request)
    agent_request = AgentRequest(
        request_id=_header(request, "x-request-id", "") or _default_request_id(),
        channel_id=_header(request, "x-channel-id", "http"),
        session_id=session_id or None,
        req_method=req_method,
        params=body,
        is_stream=is_stream,
        metadata=metadata,
        user_id=user_id,
    )
    return RequestContext(
        request=agent_request,
        sink=sink,
        connection_id=HTTP_CONNECTION_ID,
        services=AgentServerServices(app_services),
    )


def _chat_method(body: dict[str, Any]) -> ReqMethod:
    raw = str(body.get("req_method") or ReqMethod.CHAT_SEND.value)
    try:
        method = ReqMethod(raw)
    except ValueError:
        return ReqMethod.CHAT_SEND
    if method in {ReqMethod.CHAT_SEND, ReqMethod.CHAT_RESUME, ReqMethod.CHAT_ANSWER}:
        return method
    return ReqMethod.CHAT_SEND


async def _context_from_body(
    app_services: AppServices,
    request: Request,
    *,
    req_method: ReqMethod,
    sink: UnaryHTTPSink,
) -> RequestContext:
    return _context_from_mapping(
        app_services,
        await _read_json(request),
        req_method=req_method,
        sink=sink,
        is_stream=False,
    )


def _context_from_mapping(
    app_services: AppServices,
    body: dict[str, Any],
    *,
    req_method: ReqMethod,
    sink: Any,
    is_stream: bool,
) -> RequestContext:
    params = body.get("params")
    metadata = body.get("metadata")
    if isinstance(metadata, dict):
        # Request-scoped credentials must not come from client-supplied metadata.
        metadata = {key: value for key, value in metadata.items() if key != METADATA_KEY}
    else:
        metadata = None
    agent_request = AgentRequest(
        request_id=str(body.get("request_id") or "") or _default_request_id(),
        channel_id=str(body.get("channel_id") or "http"),
        session_id=str(body.get("session_id") or "") or None,
        req_method=req_method,
        params=params if isinstance(params, dict) else {},
        is_stream=is_stream,
        metadata=metadata,
        user_id=str(body.get("user_id") or "").strip(),
    )
    return RequestContext(
        request=agent_request,
        sink=sink,
        connection_id=HTTP_CONNECTION_ID,
        services=AgentServerServices(app_services),
    )


def _content_length(scope: Scope) -> int | None:
    raw = Headers(scope=scope).get("content-length")
    if raw is None:
        return None
    try:
        size = int(raw)
    except ValueError:
        return None
    if size < 0:
        return None
    return size


def _payload_too_large() -> JSONResponse:
    return JSONResponse(
        {
            "ok": False,
            "payload": {
                "code": "PAYLOAD_TOO_LARGE",
                "error": "request body exceeds the size limit",
            },
        },
        status_code=413,
    )


async def _read_bounded_body(receive: Receive) -> bytes | None:
    """按块读取。超过上限就停，不再把剩下的收进来。客户端先断开时返回 None。"""
    chunks: list[bytes] = []
    total = 0
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return None
        if message["type"] != "http.request":
            continue
        piece = message.get("body", b"")
        total += len(piece)
        if total > AGENT_WS_MAX_MESSAGE_BYTES:
            raise _RequestBodyTooLarge
        if piece:
            chunks.append(piece)
        if not message.get("more_body", False):
            return b"".join(chunks)


def _replay_body(body: bytes, receive: Receive) -> Receive:
    """先交还已经读完的正文，之后继续听真正的断开。

    第二次读取就返回 ``http.disconnect`` 会让流式响应以为客户端已经离开，
    ``chat/completions`` 和 ``events/stream`` 会在第一帧后被取消。
    """
    sent = False

    async def replay() -> Message:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await receive()

    return replay


async def _read_json(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _session_id_from_scope(scope: Scope) -> str:
    """只看请求头和查询串，不读正文，避免把流式连接提前消费掉。"""
    headers = {
        name.decode("latin-1").lower(): value.decode("latin-1")
        for name, value in scope.get("headers") or []
    }
    header = headers.get("x-session-id", "").strip()
    if header:
        return header
    query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
    values = query.get("session_id") or []
    return str(values[0]).strip() if values else ""


async def _session_id_from_request(request: Request) -> str:
    header = str(request.headers.get("x-session-id") or "").strip()
    if header:
        return header
    path_id = str((request.path_params or {}).get("session_id") or "").strip()
    if path_id:
        return path_id
    query = str(request.query_params.get("session_id") or "").strip()
    if query:
        return query
    body = await _read_json(request)
    return str(body.get("session_id") or "").strip()
