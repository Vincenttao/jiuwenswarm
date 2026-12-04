"""Native contract review uses the real AgentServer runtime chat route."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from jiuwenswarm.common.schema.agent import AgentResponse
from jiuwenswarm.server.agent_http_routes import build_http_app
from jiuwenswarm.server.app_services import AppServices
from jiuwenswarm.server.runtime.session.contract_review_commands import ContractReviewCommandStore


class NativeChatRouteTest(unittest.IsolatedAsyncioTestCase):
    async def test_trusted_chat_route_commits_one_command_and_ordinary_chat_passes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "contract_review_commands.sqlite"
            source = {"user_id": "alice", "project_id": "bridge"}
            ordinary = AsyncMock()

            async def run_model(ctx):
                await ctx.sink.send_response(AgentResponse(request_id=ctx.request.request_id,
                                                          channel_id=ctx.request.channel_id,
                                                          ok=True, payload={"model": "ordinary"}))

            ordinary.side_effect = run_model
            with patch("jiuwenswarm.server.agent_http_routes._register_declared_routes"):
                app = build_http_app(AppServices())
            headers = {"x-user-id": "alice", "x-session-id": "session-a", "x-channel-id": "web"}
            trusted = dict(headers, **{"x-jiuwen-gateway-internal": "test-gateway-token"})
            data = {"query": "核对付款", "contract_review": {"submissionKey": "send-1", "files": [
                {"fileRef": "pdf-1", "filename": "合同.pdf", "role": "contract"},
            ]}}
            endpoint = "/api/v1/chat/completions"
            with patch.dict("os.environ", {"REVIEW_NATIVE_HOST_ID": "desktop",
                                          "JIUWENSWARM_GATEWAY_INTERNAL_TOKEN": "test-gateway-token"}), \
                    patch("jiuwenswarm.common.utils.get_agent_sessions_dir", return_value=root / "sessions"), \
                    patch("jiuwenswarm.server.runtime.session.session_metadata.get_session_metadata", return_value=source), \
                    patch("jiuwenswarm.server.http_chat.handle_http_chat", ordinary):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    rejected = await client.post(endpoint, headers=headers, json=data)
                    self.assertEqual(403, rejected.status_code)
                    legacy = await client.post("/api/v1/chat", headers=trusted, json={
                        "user_id": "alice", "session_id": "session-a", "params": data,
                    })
                    self.assertEqual(403, legacy.status_code)
                    invalid = await client.post(endpoint, headers=trusted, json=dict(data, contract_review=None))
                    self.assertEqual(400, invalid.status_code)
                    accepted = await client.post(endpoint, headers=trusted, json=data)
                    self.assertEqual(202, accepted.status_code, accepted.text)
                    retried = await client.post(endpoint, headers=trusted, json=data)
                    self.assertEqual(202, retried.status_code, retried.text)
                    self.assertEqual(accepted.json()["data"]["messageId"], retried.json()["data"]["messageId"])
                    stream = await client.post(endpoint, headers=dict(trusted, Accept="text/event-stream"), json=data)
                    self.assertEqual(200, stream.status_code, stream.text)
                    self.assertIn("text/event-stream", stream.headers["content-type"])
                    frames = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")]
                    self.assertEqual(1, len(frames))
                    self.assertEqual(accepted.json()["data"]["messageId"], frames[0]["payload"]["messageId"])
                    changed = await client.post(endpoint, headers=trusted, json=dict(data, query="变更委托"))
                    self.assertEqual(409, changed.status_code)
                    forged = await client.post(endpoint, headers=dict(trusted, **{"x-user-id": "bob"}), json=data)
                    self.assertEqual(403, forged.status_code)
                    ordinary.assert_not_awaited()
                    normal = await client.post(endpoint, headers=headers, json={"query": "普通对话"})
                    self.assertEqual({"model": "ordinary"}, normal.json()["data"])
                    ordinary.assert_awaited_once()
            store = ContractReviewCommandStore(database)
            command = store.claim(now=10, lease_seconds=5)
            self.assertEqual(accepted.json()["data"]["messageId"], command.message_id)
            self.assertEqual({"project": "bridge"}, command.target)
            self.assertEqual("核对付款", command.message["content"])
            self.assertIsNone(store.claim(now=10, lease_seconds=5))

    async def test_native_supplement_admission_resolves_the_original_reply_card_before_queueing(self):
        import hashlib

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "contract_review_commands.sqlite"
            store = ContractReviewCommandStore(path)
            source = store.submit("desktop", "alice", "original", "original-intake", "intake",
                                  {"content": "审查付款安排", "files": []}, {"project": "bridge"})
            lease = store.claim(now=10, lease_seconds=5)
            self.assertTrue(store.complete(source.message_id, lease.lease_token, {
                "planId": "p1", "rev": 1, "intakeId": "i1", "digest": "a" * 64,
            }, now=11))
            origin = store.read_scoped(path, host_id="desktop", actor_id="alice", session_id="original",
                                       message_id=source.message_id)
            roster = [{"memberId": "legal-1", "specialty": "legal", "expert": "legal-v1"},
                      {"memberId": "finance-1", "specialty": "finance", "expert": "finance-v1"}]
            self.assertTrue(store.import_native_confirmation(origin, "run-1", roster, plan_rev=2))
            fields = {"memberId": "finance-1", "attempt": 1, "requestId": "needs-measurement",
                      "role": "bill-of-quantities"}
            card_id = "supplement-" + hashlib.sha256(
                json.dumps(["run-1", "finance-1", 1, "needs-measurement"], separators=(",", ":")).encode(),
            ).hexdigest()
            from jiuwenswarm.server.runtime.session.contract_review_projection import ContractReviewProjectionStore
            projection = ContractReviewProjectionStore(path)
            projection.upsert_review_event(
                host_id="desktop", session_id="original", project_id="bridge", kind="card", entity_id=card_id,
                event_id="fixture-supplement", version=1, payload={
                    "type": "supplement-request", "messageId": source.message_id, "planId": "p1",
                    "planRev": 2, "runId": "run-1", **fields,
                },
            )
            file_ref = "d" * 64
            upload = {"fileRef": file_ref, "filename": f"review-{file_ref}.pdf", "role": "bill-of-quantities"}
            payload = {"query": "", "contract_review": {
                "replyTo": card_id, "submissionKey": "supp-1", "usageDecision": "pending", "files": [upload],
                "memberId": "legal-1", "project": "other",
            }}
            headers = {"x-user-id": "alice", "x-session-id": "original", "x-channel-id": "web",
                       "x-jiuwen-gateway-internal": "test-gateway-token"}
            ordinary = AsyncMock()
            with patch("jiuwenswarm.server.agent_http_routes._register_declared_routes"):
                app = build_http_app(AppServices())
            with patch.dict("os.environ", {"REVIEW_NATIVE_HOST_ID": "desktop",
                                             "JIUWENSWARM_GATEWAY_INTERNAL_TOKEN": "test-gateway-token"}), \
                    patch("jiuwenswarm.common.utils.get_agent_sessions_dir", return_value=root / "sessions"), \
                    patch("jiuwenswarm.server.runtime.session.session_metadata.get_session_metadata",
                          return_value={"user_id": "alice", "project_id": "bridge"}), \
                    patch("jiuwenswarm.server.runtime.session.contract_review_chat_source._require_managed_upload") as staged, \
                    patch("jiuwenswarm.server.http_chat.handle_http_chat", ordinary):
                url = "/api/v1/chat/completions"
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    copied = await client.post(url, headers=dict(headers, **{"x-session-id": "other"}), json=payload)
                    self.assertIn(copied.status_code, (403, 404), copied.text)
                    self.assertIsNone(store.claim(now=12, lease_seconds=5, branch="supplement"))
                    staged.assert_not_called()
                    wrong_role = {"query": payload["query"], "contract_review": {
                        **payload["contract_review"], "files": [dict(upload, role="drawing")],
                    }}
                    wrong = await client.post(url, headers=headers, json=wrong_role)
                    self.assertIn(wrong.status_code, (400, 422))
                    self.assertIsNone(store.claim(now=12, lease_seconds=5, branch="supplement"))
                    accepted = await client.post(url, headers=headers, json=payload)
                    self.assertEqual(202, accepted.status_code, accepted.text)
                    first = accepted.json()["data"]["messageId"]
                    replay = await client.post(url, headers=headers, json=payload)
                    self.assertEqual(first, replay.json()["data"]["messageId"])
                    changed = await client.post(url, headers=headers, json=dict(payload, query="变更提交"))
                    self.assertEqual(409, changed.status_code)
                    claim = store.claim(now=12, lease_seconds=5, branch="supplement")
                    self.assertEqual(first, claim.message_id)
                    self.assertEqual({"project": "bridge", "replyTo": card_id, "sourceMessageId": source.message_id,
                                      "planId": "p1", "planRev": 2, "runId": "run-1", **fields}, claim.target)
                    self.assertEqual({"content": "", "usageDecision": "pending", "files": [upload]},
                                     claim.message)
                    self.assertIsNone(store.claim(now=12, lease_seconds=5, branch="supplement"))
                    self.assertIsNone(store.claim(now=12, lease_seconds=5, branch="intake"))
                    staged.assert_called_with("original", "alice", "bridge", file_ref, upload["filename"])
                    ordinary.assert_not_awaited()
                    status_url = f"/api/v1/contract-review/commands/{first}"
                    queued = await client.get(status_url, headers=headers)
                    self.assertEqual({"messageId": first, "status": "pending"}, queued.json()["data"])
                    committed = {"submissionId": "paid-1", "usageDecision": "pending"}
                    self.assertTrue(store.complete(first, claim.lease_token, committed, now=13))

                    async def current_receipt(command, route, **_):
                        self.assertEqual(first, command.message_id)
                        self.assertEqual(f"/members/finance-1/supplements/receipts/{first}?attempt=1&requestId=needs-measurement",
                                         route)
                        return httpx.Response(200, json=dict(committed, private="sensitive raw detail"))

                    with patch("jiuwenswarm.server.agent_http_routes._request_native_review_api",
                               side_effect=current_receipt):
                        ready = await client.get(status_url, headers=headers)
                        self.assertEqual(200, ready.status_code, ready.text)
                        self.assertEqual({"messageId": first, "status": "supplement_received",
                                          "supplement": {"submissionId": "paid-1", "usageDecision": "pending"}},
                                         ready.json()["data"])
                        self.assertNotIn("resume-1", ready.text)
                        self.assertNotIn("sensitive raw detail", ready.text)
                    with patch("jiuwenswarm.server.agent_http_routes._request_native_review_api",
                               return_value=httpx.Response(200, json={
                                   "submissionId": "paid-1", "usageDecision": "revision",
                                   "bodyVersion": "V2", "runFrozen": True,
                               })):
                        current = await client.get(status_url, headers=headers)
                        self.assertEqual(200, current.status_code, current.text)
                        self.assertEqual({"messageId": first, "status": "supplement_received",
                                          "supplement": {"submissionId": "paid-1", "usageDecision": "revision"}},
                                         current.json()["data"])
                    with patch("jiuwenswarm.server.agent_http_routes._request_native_review_api",
                               return_value=httpx.Response(403)):
                        denied = await client.get(status_url, headers=headers)
                        self.assertEqual(404, denied.status_code)
                        self.assertNotIn("paid-1", denied.text)

    async def test_native_plan_receipt_requires_the_original_session_and_current_access(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            record = ContractReviewCommandStore(root / "contract_review_commands.sqlite")
            message = record.submit("desktop", "alice", "original", "first", "intake",
                                    {"content": "核对付款", "files": []}, {"project": "bridge"})
            plan = {"planId": "P1", "rev": 2, "digest": "a" * 64, "members": [
                {"specialty": "legal", "selectedExpert": "legal"},
            ]}
            roles = {"original": {"user_id": "alice", "project_id": "bridge"},
                     "another": {"user_id": "alice", "project_id": "bridge"}}
            with patch("jiuwenswarm.server.agent_http_routes._register_declared_routes"):
                app = build_http_app(AppServices())
            headers = {"x-user-id": "alice", "x-session-id": "original", "x-channel-id": "web",
                       "x-jiuwen-gateway-internal": "test-gateway-token"}
            path = f"/api/v1/contract-review/commands/{message.message_id}"
            project_access = True
            project_checks = []

            def review_access(request):
                project_checks.append(request)
                self.assertEqual("GET", request.method)
                self.assertEqual("/v1/projects/bridge/plans/P1/revisions/2", request.url.path)
                self.assertTrue(request.headers["authorization"].startswith("Bearer "))
                return httpx.Response(200 if project_access else 403, json={})

            with patch.dict("os.environ", {"REVIEW_NATIVE_HOST_ID": "desktop",
                                          "JIUWENSWARM_GATEWAY_INTERNAL_TOKEN": "test-gateway-token",
                                          "REVIEW_API_URL": "http://review.test",
                                          "REVIEW_WORKBENCH_SIGNING_KEY": "dedicated-test-review-signing-key"}), \
                    patch("jiuwenswarm.common.utils.get_agent_sessions_dir", return_value=root / "sessions"), \
                    patch("jiuwenswarm.server.runtime.session.session_metadata.get_session_metadata",
                          side_effect=lambda session_id, **_: roles.get(session_id)), \
                    patch("jiuwenswarm.server.agent_http_routes._native_review_http_client",
                          return_value=httpx.AsyncClient(base_url="http://review.test",
                                                        transport=httpx.MockTransport(review_access)), create=True):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    no_token = {name: value for name, value in headers.items() if name != "x-jiuwen-gateway-internal"}
                    self.assertEqual(403, (await client.get(path, headers=no_token)).status_code)
                    pending = await client.get(path, headers=headers)
                    self.assertEqual(200, pending.status_code, pending.text)
                    self.assertEqual({"messageId": message.message_id, "status": "pending"}, pending.json()["data"])
                    claimed = record.claim(now=10, lease_seconds=5)
                    self.assertTrue(record.complete(message.message_id, claimed.lease_token, plan, now=11))
                    ready = await client.get(path, headers=headers)
                    self.assertEqual(200, ready.status_code, ready.text)
                    self.assertEqual("no-store", ready.headers.get("cache-control"))
                    self.assertEqual({"messageId": message.message_id, "status": "plan_ready", "plan": plan},
                                     ready.json()["data"])
                    failed = record.submit("desktop", "alice", "original", "second", "intake",
                                           {"content": "核对另一份", "files": []}, {"project": "bridge"})
                    taken = record.claim(now=12, lease_seconds=5)
                    self.assertTrue(record.complete(failed.message_id, taken.lease_token,
                                                   {"code": "PDF_PAGE_NO_TEXT", "page": 2,
                                                    "detail": "private data"}, now=13))
                    finished = await client.get(f"/api/v1/contract-review/commands/{failed.message_id}", headers=headers)
                    self.assertEqual({"messageId": failed.message_id, "status": "failed",
                                      "error": {"code": "PDF_PAGE_NO_TEXT", "page": 2}}, finished.json()["data"])
                    self.assertEqual(1, len(project_checks))
                    project_access = False
                    project_revoked = await client.get(path, headers=headers)
                    self.assertEqual(404, project_revoked.status_code)
                    self.assertNotIn("P1", project_revoked.text)
                    project_access = True
                    unrelated = dict(headers, **{"x-session-id": "another"})
                    self.assertEqual(404, (await client.get(path, headers=unrelated)).status_code)
                    self.assertEqual(404, (await client.get(path, headers=dict(headers, **{"x-user-id": "bob"}))).status_code)
                    roles["original"]["project_id"] = "unrelated"
                    revoked = await client.get(path, headers=headers)
                    self.assertEqual(404, revoked.status_code)
                    self.assertNotIn("P1", revoked.text)

    async def test_native_edit_and_reopen_use_the_command_bound_latest_plan(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = ContractReviewCommandStore(root / "contract_review_commands.sqlite")
            command = store.submit("desktop", "alice", "original", "first", "intake",
                                   {"content": "核对付款", "files": []}, {"project": "bridge"})
            plan = {"planId": "P1", "rev": 1, "digest": "a" * 64, "instruction": "核对付款",
                    "members": [{"specialty": "legal", "selectedExpert": "legal-1"}], "additions": []}
            claimed = store.claim(now=10, lease_seconds=5)
            self.assertTrue(store.complete(command.message_id, claimed.lease_token, plan, now=11))
            replacement = {"rev": 1, "action": "choose", "specialty": "legal",
                           "expert": "legal-2", "reason": "补充桥梁施工合同经验"}
            current = dict(plan)
            calls = []

            def review_api(request):
                self.assertEqual("/v1/projects/bridge/plans/P1", request.url.path)
                self.assertTrue(request.headers["authorization"].startswith("Bearer "))
                calls.append(request.method)
                if request.method == "GET":
                    return httpx.Response(200, json=current)
                self.assertEqual("PATCH", request.method)
                self.assertEqual(replacement, json.loads(request.content))
                if current["rev"] != replacement["rev"]:
                    return httpx.Response(409, json={"code": "REVISION_CONFLICT", "detail": "private"})
                current.update(rev=2, digest="b" * 64,
                               members=[{"specialty": "legal", "selectedExpert": "legal-2",
                                         "reason": replacement["reason"]}])
                return httpx.Response(200, json=current)

            with patch("jiuwenswarm.server.agent_http_routes._register_declared_routes"):
                app = build_http_app(AppServices())
            path = f"/api/v1/contract-review/commands/{command.message_id}/plan"
            headers = {"x-user-id": "alice", "x-session-id": "original", "x-channel-id": "web",
                       "x-jiuwen-gateway-internal": "test-gateway-token"}
            async with httpx.AsyncClient(transport=httpx.MockTransport(review_api)) as backend:
                with patch.dict("os.environ", {"REVIEW_NATIVE_HOST_ID": "desktop",
                                              "JIUWENSWARM_GATEWAY_INTERNAL_TOKEN": "test-gateway-token",
                                              "REVIEW_API_URL": "http://review.test",
                                              "REVIEW_WORKBENCH_SIGNING_KEY": "dedicated-test-review-signing-key"}), \
                        patch("jiuwenswarm.common.utils.get_agent_sessions_dir", return_value=root / "sessions"), \
                        patch("jiuwenswarm.server.runtime.session.session_metadata.get_session_metadata",
                              return_value={"user_id": "alice", "project_id": "bridge"}), \
                        patch("jiuwenswarm.server.agent_http_routes._native_review_http_client", return_value=backend):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                        opened = await client.get(path, headers=headers)
                        self.assertEqual(200, opened.status_code, opened.text)
                        self.assertEqual(plan, opened.json()["data"]["plan"])
                        self.assertEqual("no-store", opened.headers.get("cache-control"))
                        body = dict(replacement, planId="P1")
                        copied = dict(headers, **{"x-session-id": "different"})
                        self.assertEqual(404, (await client.get(path, headers=copied)).status_code)
                        self.assertEqual(404, (await client.patch(path, headers=copied, json=body)).status_code)
                        self.assertEqual(404, (await client.patch(path, headers=headers,
                                                                 json=dict(body, planId="P2"))).status_code)
                        self.assertEqual(400, (await client.patch(path, headers=headers,
                                                                 json=dict(body, reason=" "))).status_code)
                        self.assertEqual(["GET"], calls)

                        edited = await client.patch(path, headers=headers, json=body)
                        self.assertEqual(200, edited.status_code, edited.text)
                        self.assertEqual({"messageId": command.message_id, "status": "plan_ready", "plan": current},
                                         edited.json()["data"])
                        reopened = await client.get(path, headers=headers)
                        self.assertEqual(current, reopened.json()["data"]["plan"])
                        stale = await client.patch(path, headers=headers, json=body)
                        self.assertEqual(409, stale.status_code, stale.text)
                        self.assertEqual("REVISION_CONFLICT", stale.json()["error"]["code"])
                        self.assertNotIn("private", stale.text)

    async def test_native_refresh_keeps_the_original_command_and_recovers_a_lost_ack(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = ContractReviewCommandStore(root / "contract_review_commands.sqlite")
            command = store.submit("desktop", "alice", "original", "first", "intake",
                                   {"content": "核对付款", "files": []}, {"project": "bridge"})
            plan = {"intakeId": "i1", "planId": "P1", "rev": 1, "digest": "a" * 64, "instruction": "核对付款",
                    "members": [{"specialty": "legal", "selectedExpert": "legal-1"}], "additions": []}
            claimed = store.claim(now=10, lease_seconds=5)
            self.assertTrue(store.complete(command.message_id, claimed.lease_token, plan, now=11))
            current = dict(plan)
            calls = []

            def review_api(request):
                self.assertTrue(request.headers["authorization"].startswith("Bearer "))
                calls.append(request.method)
                if request.method == "GET":
                    self.assertEqual("/v1/projects/bridge/plans/P1", request.url.path)
                    return httpx.Response(200, json=current)
                self.assertEqual("POST", request.method)
                self.assertEqual("/v1/projects/bridge/plans/P1/refresh", request.url.path)
                self.assertEqual({"rev": 1}, json.loads(request.content))
                if current["rev"] != 1:
                    return httpx.Response(409, json={"code": "REVISION_CONFLICT", "detail": "private"})
                current.update(rev=2, digest="b" * 64,
                               members=[{"specialty": "legal", "selectedExpert": "legal-2"}])
                return httpx.Response(201, json={"rev": 2})

            with patch("jiuwenswarm.server.agent_http_routes._register_declared_routes"):
                app = build_http_app(AppServices())
            path = f"/api/v1/contract-review/commands/{command.message_id}/plan"
            headers = {"x-user-id": "alice", "x-session-id": "original", "x-channel-id": "web",
                       "x-jiuwen-gateway-internal": "test-gateway-token"}
            async with httpx.AsyncClient(transport=httpx.MockTransport(review_api)) as backend:
                with patch.dict("os.environ", {"REVIEW_NATIVE_HOST_ID": "desktop",
                                              "JIUWENSWARM_GATEWAY_INTERNAL_TOKEN": "test-gateway-token",
                                              "REVIEW_API_URL": "http://review.test",
                                              "REVIEW_WORKBENCH_SIGNING_KEY": "dedicated-test-review-signing-key"}), \
                        patch("jiuwenswarm.common.utils.get_agent_sessions_dir", return_value=root / "sessions"), \
                        patch("jiuwenswarm.server.runtime.session.session_metadata.get_session_metadata",
                              return_value={"user_id": "alice", "project_id": "bridge"}), \
                        patch("jiuwenswarm.server.agent_http_routes._native_review_http_client", return_value=backend):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                        body = {"planId": "P1", "rev": 1}
                        self.assertEqual(404, (await client.post(path, headers=dict(
                            headers, **{"x-session-id": "different"}), json=body)).status_code)
                        self.assertEqual(404, (await client.post(path, headers=headers,
                                                                 json=dict(body, planId="P2"))).status_code)
                        self.assertEqual(400, (await client.post(path, headers=headers,
                                                                 json=dict(body, rev=True))).status_code)
                        self.assertEqual([], calls)

                        for _ in range(2):
                            refreshed = await client.post(path, headers=headers, json=body)
                            self.assertEqual(200, refreshed.status_code, refreshed.text)
                            self.assertEqual({"messageId": command.message_id, "status": "plan_ready", "plan": current},
                                             refreshed.json()["data"])
                            self.assertEqual("no-store", refreshed.headers["cache-control"])
                            self.assertNotIn("private", refreshed.text)
                        self.assertEqual(["POST", "GET", "POST", "GET"], calls)

    async def test_native_conflict_read_and_decision_are_bound_to_the_original_run_and_session(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = ContractReviewCommandStore(root / "contract_review_commands.sqlite")
            command = store.submit("desktop", "alice", "original", "first", "intake",
                                   {"content": "核对付款", "files": []}, {"project": "bridge"})
            plan = {"intakeId": "i1", "planId": "P1", "rev": 1, "digest": "a" * 64, "instruction": "核对付款",
                    "members": [{"specialty": "legal", "selectedExpert": "legal-1"}], "additions": []}
            claimed = store.claim(now=10, lease_seconds=5)
            self.assertTrue(store.complete(command.message_id, claimed.lease_token, plan, now=11))
            plan.update(project="bridge", runId="run-1", confirmation={
                "runId": "run-1", "hostInstance": "desktop", "sessionId": "original",
                "messageId": command.message_id,
                "members": [{"memberId": "legal-1", "specialty": "legal", "expert": "legal-1"}],
            })
            proof = {"runId": "run-1", "memberId": "legal-1", "attempt": 1}
            digest = "c" * 64
            decision = {"expectedRevision": 2, "digest": digest, "decision": "adopt",
                        "reason": "补充付款记录"}
            opinion = {"member": "legal-1", "expert": "legal-1", "attempt": 1, "revision": 2,
                       "opinion": {"findings": [{"item": "付款条件", "result": "待核对",
                                                "basis": {"materialId": "C1", "version": "V1",
                                                          "page": 1, "quote": "付款依据"}}]}}
            mutations = []
            receipt_mode = "complete"

            def review_api(request):
                self.assertTrue(request.headers["authorization"].startswith("Bearer "))
                if request.url.path == "/v1/projects/bridge/plans/P1":
                    return httpx.Response(200, json=plan)
                self.assertEqual("/v1/projects/bridge/runs/run-1/members/legal-1/attempts/1/opinion-conflicts/native",
                                 request.url.path)
                self.assertEqual({"hostInstance": "desktop", "sessionId": "original",
                                  "messageId": command.message_id}, dict(request.url.params))
                if request.method == "GET":
                    return httpx.Response(200, json=dict(proof, currentRevision=2, accepted=opinion,
                        conflicts=[dict(opinion, digest=digest, secret="private write detail")]))
                self.assertEqual("POST", request.method)
                payload = json.loads(request.content)
                mutations.append(payload)
                if payload == decision:
                    receipt = dict(proof, expectedRevision=2, digest=digest, decision="adopt",
                                   revision=3, secret="private")
                    if receipt_mode == "missing-run":
                        receipt.pop("runId")
                    elif receipt_mode == "wrong-revision":
                        receipt["revision"] = 2
                    return httpx.Response(200, json=receipt)
                return httpx.Response(409, json={"code": "REVISION_STALE", "detail": "private stale detail"})

            with patch("jiuwenswarm.server.agent_http_routes._register_declared_routes"):
                app = build_http_app(AppServices())
            path = f"/api/v1/contract-review/commands/{command.message_id}/opinion-conflicts"
            headers = {"x-user-id": "alice", "x-session-id": "original", "x-channel-id": "web",
                       "x-jiuwen-gateway-internal": "test-gateway-token"}
            async with httpx.AsyncClient(transport=httpx.MockTransport(review_api)) as backend:
                with patch.dict("os.environ", {"REVIEW_NATIVE_HOST_ID": "desktop",
                                              "JIUWENSWARM_GATEWAY_INTERNAL_TOKEN": "test-gateway-token",
                                              "REVIEW_API_URL": "http://review.test",
                                              "REVIEW_WORKBENCH_SIGNING_KEY": "dedicated-test-review-signing-key"}), \
                        patch("jiuwenswarm.common.utils.get_agent_sessions_dir", return_value=root / "sessions"), \
                        patch("jiuwenswarm.server.runtime.session.session_metadata.get_session_metadata",
                              return_value={"user_id": "alice", "project_id": "bridge"}), \
                        patch("jiuwenswarm.server.agent_http_routes._native_review_http_client", return_value=backend):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                        copied = dict(headers, **{"x-session-id": "different"})
                        self.assertEqual(404, (await client.get(path, params=proof, headers=copied)).status_code)
                        self.assertEqual(404, (await client.post(path, headers=copied,
                                                                json=dict(proof, **decision))).status_code)
                        self.assertEqual(404, (await client.post(path, headers=headers,
                            json=dict(proof, **decision, memberId="other"))).status_code)
                        self.assertEqual(400, (await client.post(path, headers=headers,
                            json=dict(proof, **decision, attempt=True))).status_code)
                        self.assertEqual([], mutations)

                        read = await client.get(path, params=proof, headers=headers)
                        self.assertEqual(200, read.status_code, read.text)
                        self.assertEqual(command.message_id, read.json()["data"]["messageId"])
                        self.assertEqual(digest, read.json()["data"]["view"]["conflicts"][0]["digest"])
                        self.assertNotIn("private", read.text)
                        accepted = await client.post(path, headers=headers, json=dict(proof, **decision))
                        self.assertEqual(200, accepted.status_code, accepted.text)
                        self.assertEqual(3, accepted.json()["data"]["revision"])
                        self.assertEqual("no-store", accepted.headers["cache-control"])
                        self.assertNotIn("private", accepted.text)
                        for receipt_mode in ("missing-run", "wrong-revision"):
                            incomplete = await client.post(path, headers=headers, json=dict(proof, **decision))
                            self.assertEqual(503, incomplete.status_code, incomplete.text)
                        stale = await client.post(path, headers=headers,
                            json=dict(proof, **{**decision, "expectedRevision": 1}))
                        self.assertEqual(409, stale.status_code)
                        self.assertEqual("REVISION_STALE", stale.json()["error"]["code"])
                        self.assertNotIn("private", stale.text)

    async def test_only_the_originating_session_can_confirm_a_plan_and_replay_the_java_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = ContractReviewCommandStore(root / "contract_review_commands.sqlite")
            record = store.submit("desktop", "alice", "original", "first", "intake",
                                  {"content": "核对付款", "files": []}, {"project": "bridge"})
            digest = "a" * 64
            confirmation = {"planId": "P1", "rev": 2, "digest": digest}
            origin = {"user_id": "alice", "project_id": "bridge"}
            requests = []
            receipt = {"runId": "run-1", "memberIds": ["legal-1", "finance-1"]}
            project_access = True
            expert_access = True
            confirmed = False

            def java_confirm(request):
                nonlocal confirmed
                self.assertEqual("POST", request.method)
                self.assertEqual("/v1/projects/bridge/plans/P1/confirm", request.url.path)
                self.assertTrue(request.headers["authorization"].startswith("Bearer "))
                body = json.loads(request.content)
                self.assertEqual({"rev", "digest"}, set(body))
                requests.append(body)
                if not project_access:
                    return httpx.Response(403, json={"code": "FORBIDDEN", "message": "private details"})
                if body != {"rev": 2, "digest": digest}:
                    return httpx.Response(409, json={"code": "REVISION_CONFLICT", "message": "private details"})
                if not confirmed and not expert_access:
                    return httpx.Response(403, json={"code": "EXPERT_GRANT_REVOKED", "detail": "private expert"})
                replay = confirmed
                confirmed = True
                return httpx.Response(200 if replay else 201, json=dict(receipt, replay=replay, token="private"))

            with patch("jiuwenswarm.server.agent_http_routes._register_declared_routes"):
                app = build_http_app(AppServices())
            path = f"/api/v1/contract-review/commands/{record.message_id}/confirm"
            headers = {"x-user-id": "alice", "x-session-id": "original", "x-channel-id": "web",
                       "x-jiuwen-gateway-internal": "test-gateway-token"}
            async with httpx.AsyncClient(transport=httpx.MockTransport(java_confirm)) as backend:
                with patch.dict("os.environ", {"REVIEW_NATIVE_HOST_ID": "desktop",
                                              "JIUWENSWARM_GATEWAY_INTERNAL_TOKEN": "test-gateway-token",
                                              "REVIEW_API_URL": "http://review.test",
                                              "REVIEW_WORKBENCH_SIGNING_KEY": "dedicated-test-review-signing-key"}), \
                        patch("jiuwenswarm.common.utils.get_agent_sessions_dir", return_value=root / "sessions"), \
                        patch("jiuwenswarm.server.runtime.session.session_metadata.get_session_metadata", return_value=origin), \
                        patch("jiuwenswarm.server.agent_http_routes._native_review_http_client", return_value=backend):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                        no_token = {key: value for key, value in headers.items() if key != "x-jiuwen-gateway-internal"}
                        self.assertEqual(403, (await client.post(path, headers=no_token, json=confirmation)).status_code)
                        self.assertEqual(409, (await client.post(path, headers=headers, json=confirmation)).status_code)
                        claimed = store.claim(now=10, lease_seconds=5)
                        self.assertTrue(store.complete(record.message_id, claimed.lease_token, confirmation, now=11))
                        copied = dict(headers, **{"x-session-id": "another"})
                        self.assertEqual(404, (await client.post(path, headers=copied, json=confirmation)).status_code)
                        self.assertEqual(404, (await client.post(path, headers=headers,
                                                                json=dict(confirmation, planId="P2"))).status_code)
                        self.assertEqual(400, (await client.post(path, headers=headers,
                                                                json=dict(confirmation, rev=True))).status_code)
                        self.assertEqual([], requests)
                        stale = await client.post(path, headers=headers, json=dict(confirmation, rev=1))
                        self.assertEqual(409, stale.status_code, stale.text)
                        self.assertEqual("REVISION_CONFLICT", stale.json()["error"]["code"])
                        self.assertNotIn("private", stale.text)
                        expert_access = False
                        revoked = await client.post(path, headers=headers, json=confirmation)
                        self.assertEqual(403, revoked.status_code, revoked.text)
                        self.assertEqual("EXPERT_GRANT_REVOKED", revoked.json()["error"]["code"])
                        self.assertNotIn("private expert", revoked.text)
                        expert_access = True
                        for status, replay in ((201, False), (200, True)):
                            response = await client.post(path, headers=headers, json=confirmation)
                            self.assertEqual(status, response.status_code, response.text)
                            self.assertEqual("no-store", response.headers["cache-control"])
                            self.assertEqual(dict(receipt, replay=replay, messageId=record.message_id),
                                             response.json()["data"])
                        project_access = False
                        self.assertEqual(404, (await client.post(path, headers=headers, json=confirmation)).status_code)
                        self.assertEqual(5, len(requests))
                        origin["project_id"] = "withdrawn"
                        self.assertEqual(404, (await client.post(path, headers=headers, json=confirmation)).status_code)
                        self.assertEqual(5, len(requests))

    async def test_reopened_session_recovers_plan_references_without_a_message_id(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = ContractReviewCommandStore(root / "contract_review_commands.sqlite")
            review = store.submit("desktop", "alice", "original", "first", "intake",
                                  {"content": "核对付款", "files": []}, {"project": "bridge"})
            lease = store.claim(now=10, lease_seconds=5)
            plan = {"planId": "p1", "intakeId": "i1", "rev": 1, "digest": "a" * 64, "internal": "private"}
            self.assertTrue(store.complete(review.message_id, lease.lease_token, plan, now=11))
            origin = {"user_id": "alice", "project_id": "bridge"}
            allowed = True
            checks = []

            def java_project_access(request):
                self.assertEqual("GET", request.method)
                self.assertEqual("/v1/projects/bridge/plans/p1/revisions/1", request.url.path)
                self.assertTrue(request.headers["authorization"].startswith("Bearer "))
                checks.append(request)
                return httpx.Response(200 if allowed else 403)

            with patch("jiuwenswarm.server.agent_http_routes._register_declared_routes"):
                app = build_http_app(AppServices())
            path = "/api/v1/contract-review/snapshot"
            headers = {"x-user-id": "alice", "x-session-id": "original", "x-channel-id": "web",
                       "x-jiuwen-gateway-internal": "test-gateway-token"}
            async with httpx.AsyncClient(transport=httpx.MockTransport(java_project_access)) as backend:
                with patch.dict("os.environ", {"REVIEW_NATIVE_HOST_ID": "desktop",
                                              "JIUWENSWARM_GATEWAY_INTERNAL_TOKEN": "test-gateway-token",
                                              "REVIEW_API_URL": "http://review.test",
                                              "REVIEW_WORKBENCH_SIGNING_KEY": "dedicated-test-review-signing-key"}), \
                        patch("jiuwenswarm.common.utils.get_agent_sessions_dir", return_value=root / "sessions"), \
                        patch("jiuwenswarm.server.runtime.session.session_metadata.get_session_metadata",
                              side_effect=lambda session_id, **_: origin if session_id == "original" else None), \
                        patch("jiuwenswarm.server.agent_http_routes._native_review_http_client", return_value=backend), \
                        patch("jiuwenswarm.server.runtime.session.contract_review_projection.ContractReviewProjectionStore.__init__",
                              side_effect=AssertionError("opening a snapshot must not initialize a writer")):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                        no_token = {key: value for key, value in headers.items() if key != "x-jiuwen-gateway-internal"}
                        self.assertEqual(403, (await client.get(path, headers=no_token)).status_code)
                        wrong_user = dict(headers, **{"x-user-id": "bob"})
                        wrong_session = dict(headers, **{"x-session-id": "other"})
                        self.assertEqual(404, (await client.get(path, headers=wrong_user)).status_code)
                        self.assertEqual(404, (await client.get(path, headers=wrong_session)).status_code)
                        self.assertEqual([], checks)
                        restored = await client.get(path, headers=headers)
                        self.assertEqual(200, restored.status_code, restored.text)
                        self.assertEqual("no-store", restored.headers["cache-control"])
                        snapshot = restored.json()["data"]
                        self.assertEqual(2, snapshot["highSequence"])
                        self.assertEqual(["review-coordinator"], [item["entity_id"] for item in snapshot["members"]])
                        self.assertEqual([{"messageId": review.message_id, "planId": "p1", "intakeId": "i1", "rev": 1}],
                                         [item["payload"] for item in snapshot["cards"]])
                        self.assertEqual([], snapshot["tasks"])
                        self.assertNotIn("private", restored.text)
                        self.assertNotIn(plan["digest"], restored.text)
                        allowed = False
                        denied = await client.get(path, headers=headers)
                        self.assertEqual(404, denied.status_code)
                        self.assertNotIn(review.message_id, denied.text)
                        self.assertEqual(2, len(checks))

    async def test_native_pdf_upload_replays_chunks_and_exposes_only_completed_session_files(self):
        import base64
        import hashlib

        from jiuwenswarm.server.runtime.session.contract_review_chat_source import open_native_upload

        pdf = b"%PDF-1.7\n" + (b"contract payment clause\n" * 500)
        digest = hashlib.sha256(pdf).hexdigest()
        filename = f"review-{digest}.pdf"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sessions = root / "sessions"
            for sid in ("original", "other"):
                (sessions / sid).mkdir(parents=True)
            metadata = {"user_id": "alice", "project_id": "bridge"}
            with patch("jiuwenswarm.server.agent_http_routes._register_declared_routes"):
                app = build_http_app(AppServices())
            headers = {"x-user-id": "alice", "x-session-id": "original", "x-channel-id": "web",
                       "x-jiuwen-gateway-internal": "test-gateway-token"}
            path = "/api/v1/contract-review/uploads"
            chat_path = "/api/v1/chat/completions"
            with patch.dict("os.environ", {"REVIEW_NATIVE_HOST_ID": "desktop",
                                           "JIUWENSWARM_GATEWAY_INTERNAL_TOKEN": "test-gateway-token"}), \
                    patch("jiuwenswarm.common.utils.get_agent_sessions_dir", return_value=sessions), \
                    patch("jiuwenswarm.server.runtime.session.lifecycle.get_agent_sessions_dir", return_value=sessions), \
                    patch("jiuwenswarm.server.runtime.session.session_metadata.get_session_metadata", return_value=metadata):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    def chunk(start, data):
                        return {"fileRef": digest, "offset": start, "size": len(pdf),
                                "data": base64.b64encode(data).decode("ascii")}

                    first = chunk(0, pdf[:200])
                    no_token = {name: value for name, value in headers.items() if name != "x-jiuwen-gateway-internal"}
                    self.assertEqual(403, (await client.post(path, headers=no_token, json=first)).status_code)
                    wrong_actor = dict(headers, **{"x-user-id": "bob"})
                    self.assertEqual(404, (await client.post(path, headers=wrong_actor, json=first)).status_code)
                    self.assertFalse((sessions / "original" / "uploads").exists())
                    gap = await client.post(path, headers=headers, json=chunk(200, pdf[200:]))
                    self.assertEqual(409, gap.status_code)
                    for _ in range(2):
                        response = await client.post(path, headers=headers, json=first)
                        self.assertEqual(200, response.status_code, response.text)
                        self.assertEqual({"fileRef": digest, "offset": 200, "complete": False}, response.json()["data"])
                    changed = await client.post(path, headers=headers, json=chunk(0, b"!" + pdf[1:200]))
                    self.assertEqual(409, changed.status_code)
                    data = {"query": "核对付款", "contract_review": {"submissionKey": "submit-a", "files": [
                        {"fileRef": digest, "filename": filename, "role": "contract"},
                    ]}}
                    unfinished = await client.post(chat_path, headers=headers, json=data)
                    self.assertEqual(409, unfinished.status_code, unfinished.text)
                    self.assertEqual("UPLOAD_NOT_READY", unfinished.json()["error"]["code"])
                    for _ in range(2):
                        response = await client.post(path, headers=headers, json=chunk(200, pdf[200:]))
                        self.assertEqual(200, response.status_code, response.text)
                        self.assertEqual({"fileRef": digest, "offset": len(pdf), "complete": True, "filename": filename},
                                         response.json()["data"])
                    other = dict(headers, **{"x-session-id": "other"})
                    denied = await client.post(chat_path, headers=other, json=data)
                    self.assertEqual(409, denied.status_code)
                    alias = {"query": data["query"], "contract_review": {"submissionKey": "alias", "files": [
                        {"fileRef": "legacy-alias", "filename": filename, "role": "contract"},
                    ]}}
                    denied_alias = await client.post(chat_path, headers=headers, json=alias)
                    self.assertEqual(409, denied_alias.status_code, denied_alias.text)
                    accepted = await client.post(chat_path, headers=headers, json=data)
                    self.assertEqual(202, accepted.status_code, accepted.text)
                    retry = await client.post(chat_path, headers=headers, json=data)
                    self.assertEqual(accepted.json()["data"]["messageId"], retry.json()["data"]["messageId"])
                recorded = ContractReviewCommandStore(root / "contract_review_commands.sqlite").claim(now=10, lease_seconds=5)
                self.assertEqual("核对付款", recorded.message["content"])
                stream = await open_native_upload(recorded, digest)
                self.assertEqual(pdf, b"".join([part async for part in stream]))

    async def test_native_execution_graph_and_trace_are_bound_to_the_original_command(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = ContractReviewCommandStore(root / "contract_review_commands.sqlite")
            command = store.submit("desktop", "alice", "original", "first", "intake",
                                   {"content": "核对付款", "files": []}, {"project": "bridge"})
            claimed = store.claim(now=10, lease_seconds=5)
            initial = {"planId": "p1", "intakeId": "i1", "rev": 1, "digest": "a" * 64}
            self.assertTrue(store.complete(command.message_id, claimed.lease_token, initial, now=11))
            roster = [{"memberId": "legal-1", "specialty": "legal", "expert": "legal"}]
            plan = dict(initial, project="bridge", rev=2, runId="run-1", confirmation={
                "runId": "run-1", "hostInstance": "desktop", "sessionId": "original",
                "messageId": command.message_id, "members": roster,
            })
            report_digest = "e" * 64
            plan["confirmation"]["reports"] = [{"revision": 1, "digest": report_digest}]
            report = {
                "revision": 1, "planId": "p1", "rev": 2, "bodyVersion": "V1", "digest": report_digest,
                "instruction": "核对付款", "requiresReview": False,
                "opinions": [{"member": "legal-1", "expert": "legal", "attempt": 1, "revision": 1,
                              "opinion": {"findings": [{"item": "付款条款", "result": "需核对",
                                  "comment": "计量单需复核", "basis": {"materialId": "C1", "version": "V1",
                                                                       "page": 1, "quote": "支付依据"}}]}}],
            }
            report_failure = None
            opinion_failure = None
            opinion = report["opinions"][0]
            graph = {
                "planId": "p1", "rev": 2, "bodyVersion": "V1",
                "nodes": [{"id": "C1", "kind": "contract", "label": "合同", "bodyVersion": "V1"},
                          {"id": "legal-1", "kind": "member", "label": "法务专家", "specialty": "legal",
                           "expert": "legal", "activeAttempt": 2, "state": "IN_REVIEW"},
                          {"id": "run-1:report", "kind": "report", "label": "报告",
                           "outstandingMemberIds": ["legal-1"]}],
                "edges": [{"from": "C1", "to": "legal-1"}, {"from": "legal-1", "to": "run-1:report"}],
            }
            attempts = {"activeAttempt": 2, "attempts": [
                {"attempt": 1, "syncState": "COMPLETE", "startedAt": "2026-12-04T00:00:00Z"},
                {"attempt": 2, "syncState": "SYNCING"},
            ]}
            step = {"seq": 2, "stepId": "read", "kind": "tool", "phase": "end", "toolName": "read_material",
                    "inputRefs": ["C1@V1:1"], "safeError": "public summary"}
            revoked = False
            wrong_evidence_page = False
            calls = []
            retry_writes = []
            retry_errors = {"不同理由": "RETRY_CONFLICT", "原批次已换版": "RUN_NOT_RETRYABLE",
                            "专家授权已撤销": "EXPERT_GRANT_REVOKED"}

            def upstream(request):
                if request.url.path.endswith("/retry/native"):
                    self.assertEqual("POST", request.method)
                    self.assertEqual("/v1/projects/bridge/runs/run-1/members/legal-1/retry/native", request.url.path)
                    self.assertTrue(request.headers["authorization"].startswith("Bearer "))
                    self.assertEqual({"hostInstance": "desktop", "sessionId": "original",
                                      "messageId": command.message_id}, dict(request.url.params))
                    payload = json.loads(request.content)
                    retry_writes.append(payload)
                    self.assertEqual({"attempt", "reason", "requestKey"}, set(payload))
                    self.assertRegex(payload["requestKey"], r"^[0-9a-f]{64}$")
                    if payload["reason"] in retry_errors:
                        return httpx.Response(409, json={"code": retry_errors[payload["reason"]], "detail": "private write"})
                    return httpx.Response(200, json={"project": "bridge", "memberId": "legal-1", "attempt": 2,
                                                       "private": "private write"})
                self.assertEqual("GET", request.method)
                self.assertTrue(request.headers["authorization"].startswith("Bearer "))
                path = request.url.path
                calls.append(path)
                if not path.startswith("/v1/projects/bridge/runs/"):
                    self.assertEqual("/v1/projects/bridge/plans/p1", path)
                    return httpx.Response(200, json=plan)
                tail = path.removeprefix("/v1/projects/bridge/runs/run-1/")
                if tail == "graph":
                    return httpx.Response(200, json=dict(graph, secret="private raw field"))
                if tail == "members/legal-1/attempts/1/opinions/1/native":
                    self.assertEqual({"hostInstance": "desktop", "sessionId": "original",
                                      "messageId": command.message_id}, dict(request.url.params))
                    if opinion_failure == "revoked":
                        return httpx.Response(404, json={"detail": "private revocation detail"})
                    if opinion_failure == "wrong-expert":
                        return httpx.Response(200, json=dict(opinion, expert="forged-expert"))
                    return httpx.Response(200, json=dict(opinion, private="private raw field"))
                if tail == "reports/1/native":
                    self.assertEqual({"hostInstance": "desktop", "sessionId": "original",
                                      "messageId": command.message_id}, dict(request.url.params))
                    if report_failure == "revoked":
                        return httpx.Response(404, json={"detail": "private revocation detail"})
                    if report_failure == "digest":
                        return httpx.Response(200, json=dict(report, digest="f" * 64))
                    if report_failure == "foreign-expert":
                        return httpx.Response(200, json=dict(report, opinions=[
                            dict(report["opinions"][0], expert="forged-expert")]))
                    return httpx.Response(200, json=dict(report, private="private report raw data"))
                if tail == "members/legal-1/attempts":
                    return httpx.Response(200, json=attempts)
                if tail == "members/legal-1/attempts/1/steps":
                    self.assertEqual("1", request.url.params.get("after"))
                    return httpx.Response(200, json={
                        "sourceHighSeq": 3, "finalSeq": None, "contiguousSeq": 2, "syncState": "SYNCING",
                        "lastSyncedAt": None, "events": [dict(step, secret="private output")],
                        "nextCursor": 2, "hasMore": False,
                    })
                if tail == "members/legal-1/attempts/1/steps/2/evidence":
                    if revoked or request.url.params.get("ref") != "C1@V1:1":
                        return httpx.Response(404, json={"detail": "private material identity"})
                    return httpx.Response(200, json={"materialId": "C1", "version": 1,
                                                     "page": 2 if wrong_evidence_page else 1,
                                                     "text": "引用中的付款条件", "private": "storage-path"})
                self.assertEqual("members/legal-1/attempts/1/steps/2", tail)
                if revoked == "unavailable-body":
                    return httpx.Response(200, json={"seq": 2, "redacted": True})
                return httpx.Response(200, json=dict(step, redacted=True) if revoked else step)

            with patch("jiuwenswarm.server.agent_http_routes._register_declared_routes"):
                app = build_http_app(AppServices())
            route = f"/api/v1/contract-review/commands/{command.message_id}/execution"
            headers = {"x-user-id": "alice", "x-session-id": "original", "x-channel-id": "web",
                       "x-jiuwen-gateway-internal": "gateway-test-token"}
            metadata = {"user_id": "alice", "project_id": "bridge"}
            async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as backend:
                with patch.dict("os.environ", {"REVIEW_NATIVE_HOST_ID": "desktop",
                                              "JIUWENSWARM_GATEWAY_INTERNAL_TOKEN": "gateway-test-token",
                                              "REVIEW_API_URL": "http://review.test",
                                              "REVIEW_WORKBENCH_SIGNING_KEY": "dedicated-test-review-signing-key"}), \
                        patch("jiuwenswarm.common.utils.get_agent_sessions_dir", return_value=root / "sessions"), \
                        patch("jiuwenswarm.server.runtime.session.session_metadata.get_session_metadata", return_value=metadata), \
                        patch("jiuwenswarm.server.agent_http_routes._native_review_http_client", return_value=backend):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                        copied = await client.get(route + "/graph", params={"runId": "run-1"},
                                                  headers={**headers, "x-session-id": "copied"})
                        self.assertEqual(404, copied.status_code)
                        self.assertEqual([], calls)
                        wrong = await client.get(route + "/graph", params={"runId": "run-2"}, headers=headers)
                        self.assertEqual(404, wrong.status_code)
                        bad_member = await client.get(route + "/attempts",
                                                      params={"runId": "run-1", "memberId": "other-member"}, headers=headers)
                        self.assertEqual(404, bad_member.status_code)
                        self.assertTrue(all("/plans/" in path for path in calls))
                        graph_response = await client.get(route + "/graph", params={"runId": "run-1"}, headers=headers)
                        self.assertEqual(200, graph_response.status_code, graph_response.text)
                        self.assertEqual("no-store", graph_response.headers["cache-control"])
                        self.assertEqual({"messageId": command.message_id, "runId": "run-1", "view": graph},
                                         graph_response.json()["data"])
                        report_query = {"runId": "run-1", "revision": 1}
                        report_route = route + "/report"
                        self.assertEqual(404, (await client.get(report_route, params=report_query, headers=headers)).status_code)
                        self.assertFalse(any(path.endswith("/native") for path in calls))
                        retry = {"runId": "run-1", "memberId": "legal-1", "attempt": 1, "reason": "复核正确条款"}
                        retry_path = f"/api/v1/contract-review/commands/{command.message_id}/retry"
                        copied_retry = await client.post(retry_path, json=retry,
                                                         headers={**headers, "x-session-id": "copied"})
                        self.assertEqual(404, copied_retry.status_code)
                        bad_retry = await client.post(retry_path, json=dict(retry, attempt=True), headers=headers)
                        self.assertEqual(400, bad_retry.status_code)
                        other_retry = await client.post(retry_path, json=dict(retry, memberId="another"), headers=headers)
                        self.assertEqual(404, other_retry.status_code)
                        self.assertEqual([], retry_writes)
                        for _ in range(2):
                            accepted_retry = await client.post(retry_path, json=retry, headers=headers)
                            self.assertEqual(200, accepted_retry.status_code, accepted_retry.text)
                            self.assertEqual("no-store", accepted_retry.headers["cache-control"])
                            self.assertEqual({"messageId": command.message_id, "runId": "run-1",
                                              "memberId": "legal-1", "priorAttempt": 1, "attempt": 2},
                                             accepted_retry.json()["data"])
                        self.assertEqual(2, len(retry_writes))
                        self.assertEqual(retry_writes[0], retry_writes[1])
                        conflict_retry = await client.post(retry_path, json=dict(retry, reason="不同理由"), headers=headers)
                        self.assertEqual(409, conflict_retry.status_code)
                        self.assertNotIn("private write", conflict_retry.text)
                        self.assertNotEqual(retry_writes[0]["requestKey"], retry_writes[-1]["requestKey"])
                        for reason, code in retry_errors.items():
                            blocked_retry = await client.post(retry_path, json=dict(retry, reason=reason), headers=headers)
                            self.assertEqual(409, blocked_retry.status_code)
                            self.assertEqual(code, blocked_retry.json()["error"]["code"])
                            self.assertNotIn("private write", blocked_retry.text)
                        opinion_route = route + "/opinion"
                        query = {"runId": "run-1", "memberId": "legal-1", "attempt": 1, "revision": 1}
                        before_opinion_reads = len(calls)
                        self.assertEqual(404, (await client.get(opinion_route, params=query,
                            headers={**headers, "x-session-id": "copied"})).status_code)
                        self.assertEqual(400, (await client.get(opinion_route, params=dict(query, attempt=2147483648),
                            headers=headers)).status_code)
                        self.assertEqual(before_opinion_reads, len(calls))
                        self.assertEqual(404, (await client.get(opinion_route, params=dict(query, memberId="another"),
                            headers=headers)).status_code)
                        opened_opinion = await client.get(opinion_route, params=query, headers=headers)
                        self.assertEqual(200, opened_opinion.status_code, opened_opinion.text)
                        self.assertEqual("no-store", opened_opinion.headers["cache-control"])
                        self.assertEqual({"messageId": command.message_id, "runId": "run-1", "view": opinion},
                                         opened_opinion.json()["data"])
                        for opinion_failure, expected in (("revoked", 404), ("wrong-expert", 503)):
                            denied_opinion = await client.get(opinion_route, params=query, headers=headers)
                            self.assertEqual(expected, denied_opinion.status_code)
                            self.assertNotIn("private revocation detail", denied_opinion.text)
                        imported = store.read_scoped(root / "contract_review_commands.sqlite", host_id="desktop",
                                                     actor_id="alice", session_id="original", message_id=command.message_id)
                        self.assertTrue(store.import_native_confirmation(imported, "run-1", roster, plan_rev=2,
                                                                         reports={1: report_digest}))
                        opened_report = await client.get(report_route, params=report_query, headers=headers)
                        self.assertEqual(200, opened_report.status_code, opened_report.text)
                        self.assertEqual("no-store", opened_report.headers["cache-control"])
                        self.assertEqual({"messageId": command.message_id, "runId": "run-1", "view": report},
                                         opened_report.json()["data"])
                        before_denied = len(calls)
                        copied_report = await client.get(report_route, params=report_query,
                                                        headers={**headers, "x-session-id": "copied"})
                        self.assertEqual(404, copied_report.status_code)
                        invalid_report = await client.get(report_route, params=dict(report_query, revision=2147483648),
                                                          headers=headers)
                        self.assertEqual(400, invalid_report.status_code)
                        self.assertEqual(before_denied, len(calls))
                        for failure, status_code in (("digest", 503), ("foreign-expert", 503), ("revoked", 404)):
                            report_failure = failure
                            rejected_report = await client.get(report_route, params=report_query, headers=headers)
                            self.assertEqual(status_code, rejected_report.status_code, rejected_report.text)
                            self.assertNotIn("支付依据", rejected_report.text)
                            self.assertNotIn("private revocation detail", rejected_report.text)
                        report_failure = None
                        member = {"runId": "run-1", "memberId": "legal-1"}
                        response = await client.get(route + "/attempts", params=member, headers=headers)
                        self.assertEqual(200, response.status_code, response.text)
                        self.assertEqual(attempts, response.json()["data"]["view"])
                        response = await client.get(route + "/steps", params=dict(member, attempt=1, after=1),
                                                    headers=headers)
                        self.assertEqual(200, response.status_code, response.text)
                        self.assertEqual([step], response.json()["data"]["view"]["events"])
                        response = await client.get(route + "/step", params=dict(member, attempt=1, seq=2),
                                                    headers=headers)
                        self.assertEqual(200, response.status_code, response.text)
                        self.assertEqual(step, response.json()["data"]["view"])
                        citation = dict(member, attempt=1, seq=2, ref="C1@V1:1")
                        opened = await client.get(route + "/evidence", params=citation, headers=headers)
                        self.assertEqual(200, opened.status_code, opened.text)
                        self.assertEqual("no-store", opened.headers["cache-control"])
                        self.assertEqual({"materialId": "C1", "version": 1, "page": 1, "text": "引用中的付款条件"},
                                         opened.json()["data"]["view"])
                        self.assertNotIn("storage-path", opened.text)
                        wrong_evidence_page = True
                        mismatched = await client.get(route + "/evidence", params=citation, headers=headers)
                        self.assertEqual(503, mismatched.status_code)
                        self.assertNotIn("引用中的付款条件", mismatched.text)
                        wrong_evidence_page = False
                        copied = await client.get(route + "/evidence", params=citation,
                                                  headers={**headers, "x-session-id": "copied"})
                        self.assertEqual(404, copied.status_code)
                        forged = await client.get(route + "/evidence", params=dict(citation, ref="C1@V1:p2"), headers=headers)
                        self.assertEqual(404, forged.status_code)
                        self.assertNotIn("private material identity", forged.text)
                        before_invalid = len(calls)
                        invalid = await client.get(route + "/evidence", params=dict(citation, ref="../C1@V1:p1"), headers=headers)
                        self.assertEqual(400, invalid.status_code)
                        self.assertEqual(before_invalid, len(calls))
                        revoked = True
                        denied = await client.get(route + "/evidence", params=citation, headers=headers)
                        self.assertEqual(404, denied.status_code)
                        self.assertNotIn("引用中的付款条件", denied.text)
                        response = await client.get(route + "/step", params=dict(member, attempt=1, seq=2),
                                                    headers=headers)
                        self.assertEqual(200, response.status_code, response.text)
                        self.assertEqual({"seq": 2, "kind": "tool", "redacted": True}, response.json()["data"]["view"])
                        revoked = "unavailable-body"
                        response = await client.get(route + "/step", params=dict(member, attempt=1, seq=2),
                                                    headers=headers)
                        self.assertEqual(200, response.status_code, response.text)
                        self.assertEqual({"seq": 2, "redacted": True}, response.json()["data"]["view"])

    async def test_owner_supplement_decision_is_bound_to_the_persisted_source_card(self):
        await self._exercise_owner_supplement_decision("revision")

    async def test_owner_attachment_decision_returns_only_its_public_receipt(self):
        await self._exercise_owner_supplement_decision("attachment")

    async def _exercise_owner_supplement_decision(self, usage):
        import hashlib

        from jiuwenswarm.server.runtime.session.contract_review_projection import ContractReviewProjectionStore

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "contract_review_commands.sqlite"
            store = ContractReviewCommandStore(path)
            initial = store.submit("desktop", "alice", "original", "intake-1", "intake",
                                   {"content": "核对付款", "files": []}, {"project": "bridge"})
            lease = store.claim(now=10, lease_seconds=5)
            draft = {"intakeId": "i1", "planId": "p1", "rev": 1, "digest": "a" * 64}
            self.assertTrue(store.complete(initial.message_id, lease.lease_token, draft, now=11))
            origin = store.read_scoped(path, host_id="desktop", actor_id="alice", session_id="original",
                                       message_id=initial.message_id)
            roster = [{"memberId": "finance-1", "specialty": "finance", "expert": "finance"}]
            self.assertTrue(store.import_native_confirmation(origin, "run-1", roster, plan_rev=2))
            decision = {"memberId": "finance-1", "attempt": 1, "requestId": "request-1", "role": "schedule",
                        "submissionId": "submission-1", "materialId": "S1", "version": 1}
            identity = ["run-1", "finance-1", 1, "request-1", "submission-1"]
            card_id = "supplement-decision-" + hashlib.sha256(
                json.dumps(identity, separators=(",", ":")).encode(),
            ).hexdigest()
            ContractReviewProjectionStore(path).upsert_review_event(
                host_id="desktop", session_id="original", project_id="bridge", kind="card", entity_id=card_id,
                event_id="fixture-supplement-usage", version=1, payload={
                    "type": "supplement-decision", "messageId": initial.message_id, "planId": "p1",
                    "planRev": 2, "runId": "run-1", **decision,
                },
            )
            plan = dict(draft, project="bridge", rev=2, runId="run-1", confirmation={
                "hostInstance": "desktop", "sessionId": "original", "messageId": initial.message_id,
                "runId": "run-1", "members": roster, "supplementDecisions": [decision],
            })
            posts = []
            reason = "负责人已核对用途"
            expected = {"submissionId": "submission-1", "usageDecision": usage}
            if usage == "revision":
                expected.update({"bodyVersion": "V2", "runFrozen": True})

            async def upstream(request):
                self.assertTrue(request.headers["authorization"].startswith("Bearer "))
                if request.method == "GET":
                    self.assertEqual("/v1/projects/bridge/plans/p1", request.url.path)
                    return httpx.Response(200, json=plan)
                self.assertEqual("POST", request.method)
                self.assertEqual("/v1/projects/bridge/members/finance-1/supplements/submission-1/decision",
                                 request.url.path)
                selected = json.loads(await request.aread())
                posts.append(selected)
                if selected["usageDecision"] != usage:
                    return httpx.Response(409, json={"code": "SUBMISSION_ALREADY_DECIDED",
                                                     "detail": "private-conflict"})
                self.assertEqual({"attempt": 1, "usageDecision": usage, "reason": reason}, selected)
                plan["confirmation"]["supplementDecisions"] = []
                return httpx.Response(200, json={**expected, "operationKey": "private-op",
                                                 "private": "database-diagnostic"})

            with patch("jiuwenswarm.server.agent_http_routes._register_declared_routes"):
                app = build_http_app(AppServices())
            headers = {"x-user-id": "alice", "x-session-id": "original", "x-channel-id": "web",
                       "x-jiuwen-gateway-internal": "gateway-test-token"}
            route = f"/api/v1/contract-review/commands/{initial.message_id}/supplement-decision"
            body = {"cardId": card_id, "usageDecision": usage, "reason": reason}
            async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as backend:
                with patch.dict("os.environ", {"REVIEW_NATIVE_HOST_ID": "desktop",
                                              "JIUWENSWARM_GATEWAY_INTERNAL_TOKEN": "gateway-test-token",
                                              "REVIEW_API_URL": "http://review.test",
                                              "REVIEW_WORKBENCH_SIGNING_KEY": "dedicated-test-review-signing-key"}),                         patch("jiuwenswarm.common.utils.get_agent_sessions_dir", return_value=root / "sessions"),                         patch("jiuwenswarm.server.runtime.session.session_metadata.get_session_metadata",
                              return_value={"user_id": "alice", "project_id": "bridge"}),                         patch("jiuwenswarm.server.agent_http_routes._native_review_http_client", return_value=backend):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                        copy = await client.post(route, json=body, headers=dict(headers, **{"x-session-id": "copied"}))
                        self.assertEqual(404, copy.status_code)
                        forged = await client.post(route, json=dict(body, cardId="supplement-decision-" + "f" * 64),
                                                   headers=headers)
                        self.assertEqual(404, forged.status_code)
                        for invalid in (dict(body, reason=" "), dict(body, memberId="other")):
                            self.assertEqual(400, (await client.post(route, json=invalid, headers=headers)).status_code)
                        self.assertEqual([], posts)
                        accepted = await client.post(route, json=body, headers=headers)
                        self.assertEqual(200, accepted.status_code, accepted.text)
                        self.assertEqual("no-store", accepted.headers["cache-control"])
                        self.assertEqual({"messageId": initial.message_id, "cardId": card_id, **expected},
                                         accepted.json()["data"])
                        self.assertNotIn("private-op", accepted.text)
                        restarted = await client.post(route, json=body, headers=headers)
                        self.assertEqual(accepted.json()["data"], restarted.json()["data"])
                        alternate = "revision" if usage == "attachment" else "attachment"
                        conflict = await client.post(route, json=dict(body, usageDecision=alternate), headers=headers)
                        self.assertEqual(409, conflict.status_code)
                        self.assertNotIn("private-conflict", conflict.text)

    async def test_native_event_subscription_replays_only_current_authorized_scope_in_order(self):
        import asyncio
        import sqlite3

        from jiuwenswarm.server.runtime.session.contract_review_projection import ContractReviewProjectionStore

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db = root / "contract_review_commands.sqlite"
            store = ContractReviewCommandStore(db)
            origin = store.submit("desktop", "alice", "original", "key", "intake",
                                  {"content": "核对付款", "files": []}, {"project": "bridge"})
            claim = store.claim(now=10, lease_seconds=5)
            self.assertTrue(store.complete(origin.message_id, claim.lease_token, {
                "planId": "p1", "intakeId": "i1", "rev": 1, "digest": "a" * 64,
            }, now=11))
            projection = ContractReviewProjectionStore(db)
            role = {"user_id": "alice", "project_id": "bridge"}

            def replace_card(version):
                return projection.upsert_review_event(
                    host_id="desktop", session_id="original", project_id="bridge", event_id=f"card-{version}",
                    kind="card", entity_id="i1:plan:1", version=version,
                    payload={"messageId": origin.message_id, "intakeId": "i1", "planId": "p1", "rev": 1,
                             "private": f"raw-provider-{version}"},
                )

            def upstream(request):
                self.assertEqual("GET", request.method)
                self.assertEqual("/v1/projects/bridge/plans/p1/revisions/1", request.url.path)
                return httpx.Response(200, json={})

            with patch("jiuwenswarm.server.agent_http_routes._register_declared_routes"):
                app = build_http_app(AppServices())
            headers = {"x-user-id": "alice", "x-session-id": "original", "x-channel-id": "web",
                       "x-jiuwen-gateway-internal": "gateway-test-token"}
            event_url = "/api/v1/contract-review/events"
            async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as backend:
                with patch.dict("os.environ", {"REVIEW_NATIVE_HOST_ID": "desktop",
                                               "JIUWENSWARM_GATEWAY_INTERNAL_TOKEN": "gateway-test-token",
                                               "REVIEW_API_URL": "http://review.test",
                                               "REVIEW_WORKBENCH_SIGNING_KEY": "dedicated-test-review-signing-key"}), \
                        patch("jiuwenswarm.common.utils.get_agent_sessions_dir", return_value=root / "sessions"), \
                        patch("jiuwenswarm.server.runtime.session.session_metadata.get_session_metadata", return_value=role), \
                        patch("jiuwenswarm.server.agent_http_routes._native_review_http_client", return_value=backend):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://host") as client:
                        snapshot = await client.get("/api/v1/contract-review/snapshot", headers=headers)
                        self.assertEqual(200, snapshot.status_code, snapshot.text)
                        captured = snapshot.json()["data"]
                        self.assertEqual(2, captured["highSequence"])
                        tag = captured.get("viewTag")
                        self.assertRegex(tag or "", r"^[0-9a-f]{64}$")
                        first = replace_card(2)
                        self.assertEqual(first, replace_card(2))
                        self.assertEqual({"status": "applied", "sequence": 4}, replace_card(3))

                        async def events(after, limit=1, wait=0, auth=headers):
                            return await client.get(event_url, headers=auth, params={
                                "after": after, "limit": limit, "viewTag": tag, "waitMs": wait,
                            })

                        old = await events(2)
                        self.assertEqual(200, old.status_code, old.text)
                        self.assertEqual("no-store", old.headers["cache-control"])
                        self.assertEqual({
                            "after": 2, "nextSequence": 3, "highSequence": 4, "viewTag": tag,
                            "resetRequired": False, "events": [{"sequence": 3}],
                        }, old.json()["data"])
                        current = await events(3)
                        self.assertEqual({
                            "after": 3, "nextSequence": 4, "highSequence": 4, "viewTag": tag, "resetRequired": False,
                            "events": [{"sequence": 4, "entity": {
                                "kind": "card", "entity_id": "i1:plan:1", "version": 3, "sequence": 4,
                                "payload": {"messageId": origin.message_id, "intakeId": "i1", "planId": "p1", "rev": 1},
                            }}],
                        }, current.json()["data"])
                        self.assertNotIn("raw-provider", current.text)
                        other = await events(4, auth=dict(headers, **{"x-session-id": "other"}))
                        self.assertTrue(other.json()["data"]["resetRequired"])
                        self.assertEqual([], other.json()["data"]["events"])
                        invalid = await events(9_007_199_254_740_992)
                        self.assertEqual(400, invalid.status_code)

                        listener = asyncio.create_task(events(4, wait=1200))
                        await asyncio.sleep(0.12)
                        self.assertFalse(listener.done(), "the subscription should wait for a later event")
                        self.assertEqual({"status": "applied", "sequence": 5}, replace_card(4))
                        awakened = (await listener).json()["data"]
                        self.assertEqual(5, awakened["nextSequence"])
                        self.assertEqual(4, awakened["events"][0]["entity"]["version"])

                        with sqlite3.connect(db) as conn:
                            conn.execute("DELETE FROM contract_review_events WHERE sequence=3 AND session_id='original'")
                        gap = (await events(2, limit=5)).json()["data"]
                        self.assertTrue(gap["resetRequired"])
                        self.assertEqual([], gap["events"])
                        role["user_id"] = "another-owner"
                        revoked = await events(5)
                        self.assertEqual(404, revoked.status_code)
                        self.assertNotIn("planId", revoked.text)
