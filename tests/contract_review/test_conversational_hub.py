"""FEAT-003 durable routing and real Java-compatible Hub A2A wire tests."""

from __future__ import annotations

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from functools import partial
import hashlib
import json
import sqlite3
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx

from jiuwenswarm.server.runtime.session.contract_review_commands import (
    ContractReviewCommandStore,
    RouteConflict,
    SubmissionConflict,
)
from jiuwenswarm.server.runtime.session.contract_review_conversation import (
    ConversationClassifier,
    ConversationIntakeService,
)
from jiuwenswarm.server.runtime.session.contract_review_conversation_store import (
    ConversationIntakeStore,
    conversation_digest,
)
from jiuwenswarm.server.runtime.session.contract_review_hub_client import ContractReviewHubClient
from jiuwenswarm.server.runtime.session.contract_review_hub_runner import ContractReviewHubRunner


MATERIAL = {"contentId": "C1", "version": 1, "role": "contract"}


def delegated(store: ConversationIntakeStore, message: str = "m1", session: str = "s1"):
    store.configure_route("HUB", host_id="host", session_id=session)
    original = store.register(
        host_id="host", actor_id="alice", session_id=session, project_id="bridge",
        message_id=message, content="请审查这份合同并出具报告", materials=[MATERIAL],
    )
    store.classify(message, "DELEGATE")
    return original


def task_response(request: httpx.Request, task_id: str = "task-1") -> httpx.Response:
    body = json.loads(request.content)
    if body["method"] == "GetTask":
        task_id = body["params"]["id"]
        context_id = "ctx-1"
    else:
        message = body["params"]["message"]
        context_id = message["contextId"]
        task_id = message.get("taskId", task_id)
    business = (json.loads(body["params"]["message"]["parts"][0]["text"])
                if body["method"] == "SendMessage" else {})
    if business.get("action") == "create":
        host, session, message_id = business["hostInstance"], business["sessionId"], business["messageId"]
    else:
        host, session, message_id = "host", "s1", "m1"
    snapshot = {
        "taskId": task_id, "contextId": context_id, "hostInstance": host, "sessionId": session,
        "sourceSessionId": session, "messageId": message_id, "state": "TASK_STATE_INPUT_REQUIRED",
        "planId": "p1", "revision": 1, "rev": 1,
    }
    result = {"id": task_id, "contextId": context_id, "metadata": {"snapshot": snapshot}}
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"task": result}})


class ConversationRoutingTest(unittest.IsolatedAsyncioTestCase):
    async def test_t03_attachment_question_and_delegate_classification(self):
        classifier = ConversationClassifier()
        self.assertEqual("CLARIFY", (await classifier.classify("", [MATERIAL])).kind)
        self.assertEqual("ASK", (await classifier.classify("重复计量是什么意思？", [])).kind)
        self.assertEqual("ASK", (await classifier.classify("合同审查一般有哪些步骤？", [])).kind)
        self.assertEqual("DELEGATE", (await classifier.classify("请审查这份合同并出具报告？", [MATERIAL])).kind)

    async def test_t03_first_decision_and_material_digest_survive_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ConversationIntakeStore(Path(directory) / "review.sqlite")
            service = ConversationIntakeService(store, ConversationClassifier(), "HUB")
            first = await service.admit(
                host_id="host", actor_id="alice", session_id="s1", project_id="bridge", message_id="m1",
                content="请审查这份合同并出具报告", materials=[MATERIAL],
            )
            replay = await service.admit(
                host_id="host", actor_id="alice", session_id="s1", project_id="bridge", message_id="m1",
                content="请审查这份合同并出具报告", materials=[{"materialId": "C1", "version": 1, "role": "contract"}],
            )
            self.assertEqual(first.delegation.command.message_id, replay.delegation.command.message_id)
            self.assertTrue(replay.delegation.replay)
            with self.assertRaises(ValueError):
                await service.admit(
                    host_id="host", actor_id="alice", session_id="s1", project_id="bridge", message_id="m1",
                    content="请审查这份合同并出具报告", materials=[{"contentId": "C2", "version": 1, "role": "contract"}],
                )

    def test_t04_process_death_before_classification_and_before_first_send(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "review.sqlite"
            script = """
import os, sys
from pathlib import Path
from jiuwenswarm.server.runtime.session.contract_review_conversation_store import ConversationIntakeStore
s=ConversationIntakeStore(Path(sys.argv[1])); s.configure_route('HUB',host_id='host',session_id='s1')
s.register(host_id='host',actor_id='alice',session_id='s1',project_id='bridge',message_id='m1',content='请审查合同并出具报告',materials=[{'materialId':'C1','version':1,'role':'contract'}])
os._exit(71)
"""
            result = subprocess.run([sys.executable, "-c", script, str(database)], env=os.environ.copy(), timeout=15)
            self.assertEqual(71, result.returncode)
            restarted = ConversationIntakeStore(database)
            self.assertIsNone(restarted.read("m1").classification)
            restarted.classify("m1", "DELEGATE")
            delegation = restarted.delegate("m1")
            self.assertIsNotNone(delegation.command.message_id)
            self.assertIsNone(delegation.command.receipt)
            self.assertEqual(delegation.command.message_id, restarted.delegate("m1").command.message_id)

    def test_t06_both_entry_orders_have_one_owner(self):
        for explicit_first in (False, True):
            with self.subTest(explicit_first=explicit_first), tempfile.TemporaryDirectory() as directory:
                store = ConversationIntakeStore(Path(directory) / "review.sqlite")
                delegated(store)
                barrier = __import__("threading").Barrier(2)

                def conversation():
                    barrier.wait()
                    try:
                        return store.delegate("m1")
                    except (RouteConflict, SubmissionConflict) as exc:
                        return exc

                def explicit():
                    barrier.wait()
                    try:
                        return ContractReviewCommandStore(store.commands.path).submit(
                            "host", "alice", "s1", "m1", "intake", {"content": "legacy"}, {"project": "bridge"},
                        )
                    except (RouteConflict, SubmissionConflict) as exc:
                        return exc

                with ThreadPoolExecutor(max_workers=2) as pool:
                    futures = [pool.submit(explicit if explicit_first else conversation)]
                    futures.append(pool.submit(conversation if explicit_first else explicit))
                    results = [future.result(timeout=10) for future in futures]
                self.assertEqual(1, sum(not isinstance(result, Exception) for result in results))
                self.assertEqual(1, sum(isinstance(result, Exception) for result in results))
                with sqlite3.connect(store.commands.path) as conn:
                    self.assertEqual(1, conn.execute("SELECT count(*) FROM contract_review_commands").fetchone()[0])

    def test_t07_session_scoped_epoch_and_immutable_recovery_owner(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ConversationIntakeStore(Path(directory) / "review.sqlite")
            delegated(store)
            old = store.read("m1")
            store.configure_route("LEGACY", host_id="host", session_id="s1")
            with self.assertRaises(RouteConflict):
                store.delegate("m1")
            self.assertEqual(1, store.configure_route("HUB", host_id="host", session_id="other"))
            # An old request cannot write into the new epoch, even after switching back.
            store.configure_route("HUB", host_id="host", session_id="s1")
            with self.assertRaises(RouteConflict):
                store.delegate("m1")
            committed = store.delegate("m1") if old.command_id else None
            self.assertIsNone(committed)

            other = ConversationIntakeStore(Path(directory) / "review.sqlite")
            other.configure_route("HUB", host_id="host", session_id="s2")
            committed = other.register(
                host_id="host", actor_id="alice", session_id="s2", project_id="bridge", message_id="m2",
                content="请审查合同并出具报告", materials=[MATERIAL],
            )
            other.classify("m2", "DELEGATE")
            created = other.delegate("m2")
            other.configure_route("LEGACY", host_id="host", session_id="s2")
            recovered = other.delegate("m2")
            self.assertTrue(recovered.replay)
            self.assertEqual("HUB", recovered.route)
            self.assertEqual(created.command.message_id, recovered.command.message_id)


class HubWireAndRecoveryTest(unittest.IsolatedAsyncioTestCase):
    async def test_t05_t13_java_envelope_digest_binding_and_lost_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "review.sqlite"
            store = ConversationIntakeStore(path)
            delegated(store)
            command = store.delegate("m1").command
            requests = []
            fail_first = True

            async def handler(request: httpx.Request) -> httpx.Response:
                nonlocal fail_first
                body = json.loads(request.content)
                requests.append((request, body))
                if fail_first:
                    fail_first = False
                    raise httpx.ReadTimeout("lost receipt", request=request)
                return task_response(request)

            transport = httpx.MockTransport(handler)
            client = ContractReviewHubClient(
                "http://hub", token="session-bound-token", command_store_path=path, transport=transport,
            )
            async def source_check(_):
                return None
            runner = ContractReviewHubRunner(store.commands, client, source_check)
            self.assertFalse(await runner.run_once("host"))
            pending = store.commands.read_scoped(path, host_id="host", actor_id="alice", session_id="s1", message_id=command.message_id)
            self.assertIsNone(pending.receipt)
            self.assertTrue(await runner.run_once("host"))
            self.assertEqual(2, len(requests))
            create_bodies = [json.loads(body["params"]["message"]["parts"][0]["text"]) for _, body in requests]
            self.assertEqual(create_bodies[0], create_bodies[1])
            self.assertNotIn("taskId", requests[0][1]["params"]["message"])
            self.assertEqual("SendMessage", requests[0][1]["method"])
            self.assertEqual("Bearer session-bound-token", requests[0][0].headers["Authorization"])
            business = create_bodies[0]
            self.assertEqual(1, business["version"])
            self.assertEqual("s1", business["sourceSessionId"])
            self.assertEqual([{"materialId": "C1", "version": 1, "role": "contract"}], business["materials"])
            canonical = json.dumps({"instruction": business["instruction"], "materials": business["materials"]}, ensure_ascii=False, separators=(",", ":"))
            self.assertEqual(hashlib.sha256(canonical.encode()).hexdigest(), business["digest"])
            self.assertEqual(conversation_digest("请审查这份合同并出具报告", [MATERIAL]), business["digest"])
            bound = store.commands.read_scoped(path, host_id="host", actor_id="alice", session_id="s1", message_id=command.message_id)
            self.assertEqual("task-1", bound.target["routeEpoch"]["hubTaskId"])
            self.assertEqual(requests[0][1]["params"]["message"]["contextId"], bound.target["routeEpoch"]["hubContextId"])
            await client.aclose()

    async def test_t05_non_create_uses_saved_task_and_get_uses_id(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "review.sqlite"
            store = ConversationIntakeStore(path)
            delegated(store)
            command = store.delegate("m1").command
            ContractReviewCommandStore.bind_hub_task(path, command.message_id, task_id="task-1", context_id="ctx-1", route_epoch=1)
            command = store.commands.read_scoped(path, host_id="host", actor_id="alice", session_id="s1", message_id=command.message_id)
            bodies = []
            async def handler(request):
                body = json.loads(request.content)
                bodies.append(body)
                if body["method"] == "GetTask":
                    result = task_response(request).json()["result"]["task"]
                    return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})
                return task_response(request)
            async with ContractReviewHubClient("http://hub", token="fixed", transport=httpx.MockTransport(handler)) as client:
                await client.revise_plan(command, {"planId": "p1", "expectedRevision": 1, "edit": {"action": "remove", "specialty": "legal", "reason": "调整"}})
                await client.confirm_plan(command, {"planId": "p1", "expectedRevision": 1})
                await client.supplement_review(command, {
                    "commandId": "supplement-1", "input": {"memberId": "legal-1", "content": "补充材料"},
                })
                await client.get_task(command)
            self.assertEqual("task-1", bodies[0]["params"]["message"]["taskId"])
            revised = json.loads(bodies[0]["params"]["message"]["parts"][0]["text"])
            self.assertEqual(1, revised["expectedRevision"])
            self.assertEqual("remove", revised["edit"]["action"])
            supplemented = json.loads(bodies[-2]["params"]["message"]["parts"][0]["text"])
            self.assertEqual("supplement", supplemented["action"])
            self.assertEqual("task-1", bodies[-2]["params"]["message"]["taskId"])
            self.assertEqual({"id": "task-1", "sourceSessionId": "s1"}, bodies[-1]["params"])

    async def test_dynamic_tokens_are_per_command_session_bound_and_short_lived(self):
        from jiuwenswarm.server.runtime.session.contract_review_chat_source import authorize_native_intake

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "review.sqlite"
            store = ConversationIntakeStore(path)
            delegated(store)
            command = store.delegate("m1").command
            ContractReviewCommandStore.bind_hub_task(
                path, command.message_id, task_id="task-1", context_id="ctx-1", route_epoch=1,
            )
            command = store.commands.read_scoped(
                path, host_id="host", actor_id="alice", session_id="s1", message_id=command.message_id,
            )
            tokens = []

            async def handler(request):
                tokens.append(request.headers["Authorization"].removeprefix("Bearer "))
                body = json.loads(request.content)
                result = task_response(request).json()["result"]["task"]
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

            key = b"demo-only-server-signing-key-with-32-bytes"
            async def source_check(_):
                return "bridge"
            with patch(
                "jiuwenswarm.server.runtime.session.contract_review_chat_source.recheck_native_source",
                side_effect=source_check,
            ):
                async with ContractReviewHubClient(
                    "http://hub", transport=httpx.MockTransport(handler),
                    token_authorizer=partial(authorize_native_intake, signing_key=key),
                ) as client:
                    await client.get_task(command)
                    await client.get_task(replace(command, session_id="s2"))

            self.assertNotEqual(tokens[0], tokens[1])
            for token, session in zip(tokens, ("s1", "s2")):
                payload = token.split(".")[1]
                claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
                self.assertEqual(session, claims["sourceSessionId"])
                self.assertLessEqual(claims["exp"] - claims["iat"], 300)


if __name__ == "__main__":
    unittest.main()
