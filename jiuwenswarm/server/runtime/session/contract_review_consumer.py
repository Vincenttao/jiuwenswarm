"""HTTP host lifecycle for the durable native contract-review consumer."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext, suppress
from functools import partial
from pathlib import Path

import httpx

from jiuwenswarm.common import paths, utils
from jiuwenswarm.enterprise import is_enterprise
from jiuwenswarm.enterprise.tenant.tenant_context import TenantContext
from jiuwenswarm.enterprise.tenant.tenant_paths import get_multi_tenant_user_workspace_dir

from .contract_review_chat_source import authorize_native_intake, open_native_upload
from .contract_review_commands import ContractReviewCommandStore
from .contract_review_intake_runner import NativeIntakeRunner
from .contract_review_supplement_runner import NativeSupplementRunner

logger = logging.getLogger(__name__)
_QUEUE = "contract_review_commands.sqlite"


def _existing_queue(agent: Path) -> Path | None:
    queue = agent / _QUEUE
    # SQLite opens these files itself. Never accept a linked queue or sidecar.
    candidates = [queue, *(agent / (_QUEUE + suffix) for suffix in ("-journal", "-wal", "-shm"))]
    if not any(path.is_symlink() for path in candidates) and queue.is_file():
        return queue
    return None


def _queues():
    if not is_enterprise():
        sessions = utils.get_agent_sessions_dir()
        queue = _existing_queue(sessions.parent.resolve())
        if queue is not None:
            yield None, queue
        return

    profile = paths.get_profile_data_dir()
    if profile.is_symlink() or not profile.is_dir():
        return
    prefix = paths._enterprise_tenant_dir_prefix()
    for root in profile.iterdir():
        key = root.name.removeprefix(prefix)
        if key == root.name or not key or key != key.strip() or key in {".", ".."} or "\\" in key:
            continue
        if root.is_symlink() or not root.is_dir() or get_multi_tenant_user_workspace_dir(key) != root:
            continue
        agent = root / "agent"
        if any(path.is_symlink() for path in (agent, agent / "sessions", agent / "workspace")):
            continue
        queue = _existing_queue(agent)
        if queue is not None:
            yield key, queue


async def _poll(
    client: httpx.AsyncClient, host_id: str, signing_key: bytes, *, recovery: bool = False, supplement: bool = False,
) -> None:
    from .contract_review_intake_runner import SourceForbidden
    from .contract_review_confirmation import recover_native_confirmation

    authorizer = partial(authorize_native_intake, signing_key=signing_key)
    cursors: dict[Path, tuple[int, int]] = {}
    while True:
        try:
            for tenant, queue in _queues():
                try:
                    scope = TenantContext.scoped(tenant) if tenant is not None else nullcontext()
                    with scope:
                        if tenant is not None and (
                            TenantContext.current_tenant_root() != queue.parent.parent
                            or TenantContext.current_agent_root() != queue.parent
                            or utils.get_agent_sessions_dir() != queue.parent / "sessions"
                        ):
                            continue
                        store = await asyncio.to_thread(ContractReviewCommandStore, queue)
                        if recovery:
                            cursor = cursors.get(queue)
                            after, through = cursor if cursor is not None else (0, None)
                            page, ceiling = await asyncio.to_thread(
                                store.read_recovery_page, host_id, after=after, through=through,
                            )
                            if not page or page[-1][0] == ceiling:
                                cursors.pop(queue, None)
                            else:
                                cursors[queue] = (page[-1][0], ceiling)

                            async def recover(command):
                                try:
                                    async with asyncio.timeout(12):
                                        await recover_native_confirmation(store, client, authorizer, command)
                                except SourceForbidden:
                                    pass
                                except Exception as exc:
                                    logger.warning("Native review confirmation deferred (%s)", type(exc).__name__)

                            # One bounded page per tenant per pass. A slow read does not
                            # hold back other confirmations in the page or the intake lane.
                            await asyncio.gather(*(recover(command) for _, command in page))
                        elif supplement:
                            runner = NativeSupplementRunner(store, client, authorizer, open_native_upload)
                            async with asyncio.timeout(55):
                                await runner.run_once(host_id=host_id)
                        else:
                            runner = NativeIntakeRunner(store, client, authorizer, open_native_upload)
                            # Bound the whole attempt, not just each individual HTTP operation.
                            async with asyncio.timeout(55):
                                await runner.run_once(finish_forbidden=True, host_id=host_id)
                except Exception as exc:
                    logger.warning("Native review attempt deferred (%s)", type(exc).__name__)
        except OSError as exc:
            logger.warning("Native review queue scan deferred (%s)", type(exc).__name__)
        await asyncio.sleep(0.5 if recovery else 0.25)


async def _poll_hub(hub_url: str, token: str, host_id: str, signing_key: bytes | None = None) -> None:
    from .contract_review_chat_source import authorize_native_intake, recheck_native_source
    from .contract_review_hub_client import ContractReviewHubClient
    from .contract_review_hub_runner import ContractReviewHubRunner

    token_authorizer = partial(authorize_native_intake, signing_key=signing_key) if signing_key else None

    async def hub_authorizer(command):
        await recheck_native_source(command)
        return "hub-source-authorized"

    while True:
        for tenant, queue in _queues():
            try:
                scope = TenantContext.scoped(tenant) if tenant is not None else nullcontext()
                with scope:
                    store = await asyncio.to_thread(ContractReviewCommandStore, queue)
                    async with ContractReviewHubClient(
                        hub_url, token=token, command_store_path=queue, token_authorizer=token_authorizer,
                    ) as client:
                        runner = ContractReviewHubRunner(store, client, recheck_native_source)
                        async with httpx.AsyncClient(trust_env=False) as supplement_http:
                            supplements = NativeSupplementRunner(
                                store, supplement_http,
                                partial(authorize_native_intake, signing_key=signing_key)
                                if signing_key else hub_authorizer,
                                open_native_upload, hub_only=True,
                            )
                            async with asyncio.timeout(30):
                                await runner.run_once(host_id)
                                await runner.recover_projection(host_id)
                                await supplements.run_once(host_id=host_id)
            except Exception as exc:
                logger.warning("Hub review attempt deferred (%s)", type(exc).__name__)
        await asyncio.sleep(0.25)


@asynccontextmanager
async def native_review_lifespan(_app):
    host_id = os.getenv("REVIEW_NATIVE_HOST_ID", "").strip()
    api_url = os.getenv("REVIEW_API_URL", "").strip()
    signing_key = os.getenv("REVIEW_WORKBENCH_SIGNING_KEY", "").encode("utf-8")
    hub_url = os.getenv("REVIEW_HUB_URL", "").strip()
    if not host_id or not ((api_url and signing_key) or hub_url):
        yield
        return
    from .contract_review_hub_client import ContractReviewHubClient

    tasks = []
    async with AsyncExitStack() as stack:
        if api_url and signing_key:
            client = await stack.enter_async_context(httpx.AsyncClient(
                base_url=api_url, timeout=10, trust_env=False,
            ))
            tasks.extend((
                asyncio.create_task(_poll(client, host_id, signing_key), name="native-contract-review"),
                asyncio.create_task(_poll(client, host_id, signing_key, recovery=True), name="native-review-recovery"),
                asyncio.create_task(_poll(client, host_id, signing_key, supplement=True), name="native-review-supplement"),
            ))
        if hub_url:
            # This worker is deliberately independent of the current route mode:
            # rollback must not strand commands already assigned to an older epoch.
            from .contract_review_hub_client import configured_signing_key
            tasks.append(asyncio.create_task(_poll_hub(
                hub_url, os.getenv("REVIEW_HUB_TOKEN", ""), host_id, configured_signing_key(),
            ), name="hub-contract-review"))
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with suppress(asyncio.CancelledError):
                    await task
