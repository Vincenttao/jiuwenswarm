"""A persisted WorkSwarm command drives the native intake and plan HTTP contract."""
import json
from pathlib import Path
import tempfile
import unittest

import httpx

from jiuwenswarm.server.runtime.session.contract_review_commands import ContractReviewCommandStore
from jiuwenswarm.server.runtime.session.contract_review_intake_runner import NativeIntakeRunner


class NativeIntakeRunnerTest(unittest.IsolatedAsyncioTestCase):
    async def test_uses_source_claims_streams_ordered_pdfs_and_recovers_lost_plan_response(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "review.sqlite"
            store = ContractReviewCommandStore(path)
            message = {"content": "查第二期付款", "files": [
                {"fileRef": "est/24", "role": "bill-of-quantities"},
                {"fileRef": "pdf+draft", "role": "contract"},
            ]}
            source = store.submit("desktop", "alice", "chat", "request", "intake", message, {"project": "bridge"})
            calls = []
            permissions = []
            lost_response = True

            async def authorize(command):
                permissions.append((command.actor_id, command.session_id))
                return "signed-for-alice"

            async def open_file(command, ref):
                self.assertEqual((command.actor_id, command.session_id), ("alice", "chat"))
                async def chunks():
                    yield str.encode(ref)
                return chunks()

            async def receive(request):
                nonlocal lost_response
                self.assertEqual("Bearer signed-for-alice", request.headers["authorization"])
                body = await request.aread()
                calls.append((request.method, request.url.raw_path, body))
                if request.url.path.endswith("/intakes"):
                    self.assertEqual(source.message_id, json.loads(body)["messageId"])
                    return httpx.Response(201, json={"intakeId": "i1"})
                if request.method == "PUT":
                    if body == b"pdf+draft":
                        self.assertTrue(request.url.raw_path.endswith(b"pdf%2Bdraft"))
                        return httpx.Response(201, json={"role": "contract", "contractId": "C1",
                                                         "materialId": "C1", "version": 1})
                    self.assertTrue(request.url.raw_path.endswith(b"est%2F24"))
                    return httpx.Response(201, json={"role": "bill-of-quantities", "contractId": "C1",
                                                     "materialId": "A1", "version": 1})
                if lost_response:
                    lost_response = False
                    raise httpx.ReadTimeout("response lost", request=request)
                self.assertEqual({"intakeId": "i1", "bodyVersion": "V1", "attachments": ["A1@V1"]},
                                 json.loads(body))
                return httpx.Response(200, json={"planId": "p1", "rev": 1})

            async with httpx.AsyncClient(base_url="http://review.test", transport=httpx.MockTransport(receive)) as client:
                runner = NativeIntakeRunner(store, client, authorize, open_file)
                with self.assertRaises(httpx.ReadTimeout):
                    await runner.run_once(now=10, lease_seconds=5)
                self.assertFalse(await runner.run_once(now=12, lease_seconds=5))
                restarted = NativeIntakeRunner(ContractReviewCommandStore(path), client, authorize, open_file)
                self.assertTrue(await restarted.run_once(now=16, lease_seconds=5))
                self.assertFalse(await restarted.run_once(now=17, lease_seconds=5))
            self.assertEqual([("alice", "chat"), ("alice", "chat")], permissions)
            self.assertEqual(["POST", "PUT", "PUT", "POST"] * 2, [method for method, path, body in calls])
            record = store.submit("desktop", "alice", "chat", "request", "intake", message, {"project": "bridge"})
            self.assertEqual({"planId": "p1", "rev": 1}, record.receipt)
