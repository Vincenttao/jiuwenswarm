"""AgentServer startup consumes a previously committed contract-review command."""
import asyncio
import base64
import hashlib
import hmac
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

from jiuwenswarm.server.agent_http_routes import build_http_app
from jiuwenswarm.server.app_services import AppServices
from jiuwenswarm.server.runtime.session.contract_review_commands import ContractReviewCommandStore


class NativeChatConsumerTest(unittest.IsolatedAsyncioTestCase):
    async def test_server_lifespan_recovers_existing_chat_and_reads_real_personal_upload(self):
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory)
            sessions = data / "agent" / "sessions"
            path = sessions / "native-session" / "uploads" / "bridge.pdf"
            path.parent.mkdir(parents=True)
            pdf = b"%PDF-1.7\nsource session PDF"
            path.write_bytes(pdf)
            store = ContractReviewCommandStore(sessions.parent / "contract_review_commands.sqlite")
            queued = store.submit("desktop", "alice", "native-session", "key-1", "intake",
                                  {"content": "审查付款", "files": [
                                      {"fileRef": "attached-pdf", "filename": "bridge.pdf", "role": "contract"},
                                  ]}, {"project": "bridge"})
            denied = store.submit("desktop", "old-owner", "other-session", "key-2", "intake",
                                  queued.message, {"project": "bridge"})
            scan_path = sessions / "scan-session" / "uploads" / "bridge.pdf"
            scan_path.parent.mkdir(parents=True)
            scan_pdf = b"%PDF-1.7\nscan without extractable text"
            scan_path.write_bytes(scan_pdf)
            scan = store.submit("desktop", "alice", "scan-session", "key-3", "intake",
                                queued.message, queued.target)
            key = "fixture-native-review-signing-key-with-32-bytes"
            seen = []

            async def receive(request):
                token = request.headers["Authorization"].removeprefix("Bearer ")
                header, payload, signature = token.split(".")
                claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
                expected = base64.urlsafe_b64encode(hmac.digest(
                    key.encode(), f"{header}.{payload}".encode(), hashlib.sha256)).decode().rstrip("=")
                self.assertEqual(expected, signature)
                self.assertEqual(("alice", "bridge", "workswarm-contract-review", "contract-review"),
                                 (claims["sub"], claims["project"], claims["iss"], claims["aud"]))
                body = await request.aread()
                seen.append(request.url.path)
                if request.url.path.endswith("/intakes"):
                    source = json.loads(body)
                    is_scan = source["sessionId"] == "scan-session"
                    self.assertEqual(scan.message_id if is_scan else queued.message_id, source["messageId"])
                    return httpx.Response(201, json={"intakeId": "scan" if is_scan else "i1"})
                if request.method == "PUT":
                    if "/scan/" in request.url.path:
                        self.assertEqual(scan_pdf, body)
                        return httpx.Response(422, json={"code": "PDF_PAGE_NO_TEXT",
                                                         "page": 2, "detail": "/private/example.pdf"})
                    self.assertEqual(pdf, body)
                    return httpx.Response(201, json={"role": "contract", "contractId": "C1",
                                                     "materialId": "C1", "version": 1})
                return httpx.Response(201, json={"planId": "p1", "rev": 1})

            make_client = httpx.AsyncClient
            def client_factory(*args, **kwargs):
                return make_client(*args, **kwargs, transport=httpx.MockTransport(receive))

            def metadata(session_id, **_):
                return {"user_id": "alice" if session_id in {"native-session", "scan-session"} else "other",
                        "project_id": "bridge"}

            with patch.dict("os.environ", {"REVIEW_NATIVE_HOST_ID": "desktop",
                                          "REVIEW_API_URL": "http://review.test",
                                          "REVIEW_WORKBENCH_SIGNING_KEY": key,
                                          "JIUWENSWARM_EDITION": "personal"}), \
                    patch("jiuwenswarm.common.utils.get_agent_sessions_dir", return_value=sessions), \
                    patch("jiuwenswarm.server.runtime.session.session_metadata.get_session_metadata", side_effect=metadata), \
                    patch("jiuwenswarm.server.agent_http_routes._register_declared_routes"), \
                    patch("httpx.AsyncClient", side_effect=client_factory):
                app = build_http_app(AppServices())
                async with app.router.lifespan_context(app):
                    async with asyncio.timeout(5):
                        while True:
                            finished = store.submit("desktop", "alice", "native-session", "key-1", "intake",
                                                    queued.message, queued.target)
                            rejected = store.submit("desktop", "old-owner", "other-session", "key-2", "intake",
                                                    denied.message, denied.target)
                            invalid = store.submit("desktop", "alice", "scan-session", "key-3", "intake",
                                                   scan.message, scan.target)
                            if finished.receipt and rejected.receipt and invalid.receipt:
                                break
                            await asyncio.sleep(0.02)
            self.assertEqual({"planId": "p1", "rev": 1}, finished.receipt)
            self.assertEqual("FORBIDDEN", rejected.receipt["code"])
            self.assertEqual({"code": "PDF_PAGE_NO_TEXT", "page": 2}, invalid.receipt)
            self.assertEqual(["/v1/projects/bridge/intakes", "/v1/projects/bridge/intakes/i1/materials/attached-pdf",
                              "/v1/projects/bridge/contracts/C1/plans", "/v1/projects/bridge/intakes",
                             "/v1/projects/bridge/intakes/scan/materials/attached-pdf"], seen)

    async def test_lifespan_restores_confirmed_experts_without_the_original_confirm_response(self):
        from jiuwenswarm.server.runtime.session.contract_review_projection import ContractReviewProjectionStore

        with tempfile.TemporaryDirectory() as directory:
            sessions = Path(directory) / "agent" / "sessions"
            path = sessions.parent / "contract_review_commands.sqlite"
            store = ContractReviewCommandStore(path)
            plans = {}
            unauthorized = set()
            read_latest = set()
            for index, session in enumerate(("original", "original", "other", "original", "original"), start=1):
                command = store.submit("desktop", "alice", session, f"key-{index}", "intake",
                                       {"content": "核对计量", "files": []}, {"project": "bridge"})
                lease = store.claim(now=10, lease_seconds=5)
                draft = {"project": "bridge", "planId": f"p{index}", "intakeId": f"i{index}",
                         "rev": 1, "digest": "a" * 64}
                self.assertTrue(store.complete(command.message_id, lease.lease_token, draft, now=11))
                confirmation = {
                    "hostInstance": "desktop", "sessionId": "forged" if index == 3 else session,
                    "messageId": command.message_id, "runId": f"run-{index}",
                    "members": [
                        {"memberId": f"m-{index}-legal", "specialty": "legal", "expert": "legal-v1"},
                        {"memberId": f"m-{index}-finance", "specialty": "finance", "expert": "finance-v1"},
                    ],
                }
                plans[draft["planId"]] = dict(draft, rev=2, digest="b" * 64, runId=confirmation["runId"],
                                               confirmation=confirmation) if index != 4 else draft
                if index == 5:
                    plans[draft["planId"]]["project"] = "unrelated"
            projected = ContractReviewProjectionStore(path)

            def upstream(request):
                self.assertEqual("GET", request.method, "recovery must never call confirm or dispatch")
                self.assertTrue(request.headers["authorization"].startswith("Bearer "))
                _, _, _, project, resource, plan_id, *tail = request.url.path.split("/")
                self.assertEqual(("bridge", "plans"), (project, resource))
                if plan_id in unauthorized:
                    return httpx.Response(403)
                if not tail:
                    read_latest.add(plan_id)
                return httpx.Response(200, json={} if tail else plans[plan_id])

            original_client = httpx.AsyncClient
            backend = original_client(transport=httpx.MockTransport(upstream))
            self.addAsyncCleanup(backend.aclose)

            def client_factory(*args, **kwargs):
                return original_client(*args, **kwargs, transport=httpx.MockTransport(upstream))

            def metadata(session_id, **_):
                if session_id in ("original", "other"):
                    return {"user_id": "alice", "project_id": "bridge"}
                return None

            def snapshot(session):
                return projected.read_review_snapshot(host_id="desktop", session_id=session, project_id="bridge")

            with patch.dict("os.environ", {"REVIEW_NATIVE_HOST_ID": "desktop",
                                          "REVIEW_API_URL": "http://review.test",
                                          "REVIEW_WORKBENCH_SIGNING_KEY": "fixture-native-roster-key-with-32-bytes",
                                          "JIUWENSWARM_GATEWAY_INTERNAL_TOKEN": "gateway-test-token",
                                          "JIUWENSWARM_EDITION": "personal"}), \
                    patch("jiuwenswarm.common.utils.get_agent_sessions_dir", return_value=sessions), \
                    patch("jiuwenswarm.server.runtime.session.session_metadata.get_session_metadata", side_effect=metadata), \
                    patch("jiuwenswarm.server.agent_http_routes._register_declared_routes"), \
                    patch("jiuwenswarm.server.runtime.session.contract_review_consumer.httpx", wraps=httpx) as review_http, \
                    patch("jiuwenswarm.server.agent_http_routes._native_review_http_client", return_value=backend):
                review_http.AsyncClient = client_factory
                app = build_http_app(AppServices())
                expected_tasks = {f"m-{index}-{role}" for index in (1, 2) for role in ("legal", "finance")}
                self.assertEqual([], snapshot("original")["tasks"])
                async with app.router.lifespan_context(app):
                    async with asyncio.timeout(4):
                        while len(snapshot("original")["tasks"]) < 4 or read_latest != set(plans):
                            await asyncio.sleep(0.02)
                    recovered = snapshot("original")
                    self.assertEqual(5, len(recovered["members"]))
                    self.assertEqual(expected_tasks, {task["payload"]["memberId"] for task in recovered["tasks"]})
                    self.assertEqual({"run-1", "run-2"}, {task["payload"]["runId"] for task in recovered["tasks"]})
                    self.assertEqual({"PENDING_DISPATCH"}, {task["payload"]["state"] for task in recovered["tasks"]})
                    self.assertEqual([], snapshot("other")["tasks"])
                    headers = {"x-user-id": "alice", "x-session-id": "original", "x-channel-id": "web",
                               "x-jiuwen-gateway-internal": "gateway-test-token"}
                    snapshot_url = "/api/v1/contract-review/snapshot"
                    async with original_client(transport=httpx.ASGITransport(app=app), base_url="http://host") as client:
                        response = await client.get(snapshot_url, headers=headers)
                        self.assertEqual(200, response.status_code, response.text)
                        public = response.json()["data"]
                        self.assertEqual(expected_tasks, {task["payload"]["memberId"] for task in public["tasks"]})
                        self.assertEqual(5, len(public["members"]))
                        self.assertEqual(recovered["highSequence"], public["highSequence"])
                        live = plans["p2"]["confirmation"]
                        live["activity"] = [
                            {"memberId": "m-2-legal", "attempt": 1, "memberState": "IN_REVIEW",
                             "operations": [
                                 {"operationKey": "op-admit-2", "action": "admit", "attempt": 1,
                                  "state": "ACCEPTED", "taskId": "remote-legal", "leaseToken": "private-lease"},
                                 {"operationKey": "op-resume-2", "action": "resume", "attempt": 1,
                                  "state": "PENDING_VERIFICATION", "taskId": "unverified-task"},
                                 {"operationKey": "unproven-admit", "action": "admit", "attempt": 1,
                                  "state": "ACCEPTED"},
                             ]},
                            {"memberId": "other-run-member", "attempt": 1, "memberState": "DELIVERED",
                             "operations": [], "opinion": {"state": "ACCEPTED", "revision": 19}},
                        ]
                        progress = await client.get(snapshot_url, headers=headers)
                        self.assertEqual(200, progress.status_code, progress.text)
                        legal = next(task["payload"] for task in progress.json()["data"]["tasks"]
                                     if task["payload"]["memberId"] == "m-2-legal")
                        operations = legal["activity"]["operations"]
                        self.assertEqual("remote-legal", operations[0]["taskId"])
                        self.assertEqual("PENDING_VERIFICATION", operations[1]["state"])
                        self.assertFalse(any(op["state"] == "ACCEPTED" and "taskId" not in op for op in operations))
                        for private in ("private-lease", "unverified-task", "other-run-member"):
                            self.assertNotIn(private, progress.text)
                        self.assertEqual(recovered, snapshot("original"))
                        changed_view = await client.get("/api/v1/contract-review/events", headers=headers, params={
                            "after": public["highSequence"], "limit": 4, "waitMs": 0, "viewTag": public["viewTag"],
                        })
                        self.assertEqual(200, changed_view.status_code, changed_view.text)
                        view_reset = changed_view.json()["data"]
                        self.assertTrue(view_reset["resetRequired"])
                        self.assertEqual([], view_reset["events"])
                        self.assertEqual(public["highSequence"], view_reset["highSequence"])
                        self.assertNotEqual(public["viewTag"], view_reset["viewTag"])
                        live["activity"][0]["memberState"] = "DELIVERED"
                        live["activity"][0]["opinion"] = {"state": "ACCEPTED", "revision": 1, "detail": "private-opinion"}
                        checked = await client.get(snapshot_url, headers=headers)
                        self.assertEqual(200, checked.status_code, checked.text)
                        legal = next(task["payload"] for task in checked.json()["data"]["tasks"]
                                     if task["payload"]["memberId"] == "m-2-legal")
                        self.assertEqual({"state": "ACCEPTED", "revision": 1}, legal["activity"]["opinion"])
                        live["activity"][0]["memberState"] = "DELIVERY_FAILED"
                        live["activity"][0]["retryable"] = True
                        live["activity"][0]["opinion"] = {"state": "REJECTED", "revision": 1, "reasonCode": "CITATION_REJECTED"}
                        checked = await client.get(snapshot_url, headers=headers)
                        self.assertEqual(200, checked.status_code, checked.text)
                        legal = next(task["payload"] for task in checked.json()["data"]["tasks"]
                                     if task["payload"]["memberId"] == "m-2-legal")
                        self.assertEqual({"state": "REJECTED", "revision": 1, "reasonCode": "CITATION_REJECTED"},
                                         legal["activity"]["opinion"])
                        self.assertIs(legal["activity"]["retryable"], True)

                        unauthorized.add("p2")
                        self.assertEqual(404, (await client.get(snapshot_url, headers=headers)).status_code)
                        unauthorized.clear()

                import_confirmation = ContractReviewCommandStore.import_native_confirmation
                report_acks = []

                def lose_first_report_ack(owner, command, run_id, members, **kwargs):
                    result = import_confirmation(owner, command, run_id, members, **kwargs)
                    if run_id == "run-1" and kwargs.get("reports"):
                        report_acks.append(run_id)
                        if len(report_acks) == 1:
                            raise ConnectionError("simulated lost acknowledgment after report card commit")
                    return result

                # A second host lifespan over the same DB cannot duplicate a member/task or advance the feed.
                with patch.object(ContractReviewCommandStore, "import_native_confirmation", lose_first_report_ack):
                    async with app.router.lifespan_context(app):
                        await asyncio.sleep(0.6)
                        self.assertEqual(recovered, snapshot("original"))

                        # A report can be committed after its roster import and while nobody is in the chat.
                        plans["p1"]["confirmation"]["reports"] = [
                            {"revision": 1, "digest": "c" * 64, "private": "must-not-be-stored"},
                        ]
                        plans["p3"]["confirmation"]["reports"] = [{"revision": 1, "digest": "d" * 64}]
                        async with asyncio.timeout(4):
                            while len(report_acks) < 2 or len(snapshot("original")["cards"]) == len(recovered["cards"]):
                                await asyncio.sleep(0.02)

                published = snapshot("original")
                self.assertEqual(recovered["highSequence"] + 1, published["highSequence"])
                matching = [card for card in published["cards"] if card["payload"].get("runId") == "run-1"]
                self.assertEqual(1, len(matching))
                self.assertEqual("run-1:report:1", matching[0]["entity_id"])
                self.assertEqual({
                    "type": "report", "messageId": plans["p1"]["confirmation"]["messageId"],
                    "planId": "p1", "planRev": 2, "runId": "run-1", "revision": 1, "digest": "c" * 64,
                }, matching[0]["payload"])
                self.assertFalse(any(card["payload"].get("type") == "report" for card in snapshot("other")["cards"]))

                # Replaying the same committed fact after another restart leaves one card and one feed event.
                async with app.router.lifespan_context(app):
                    await asyncio.sleep(0.75)
                    self.assertEqual(published, snapshot("original"))
                    async with original_client(transport=httpx.ASGITransport(app=app), base_url="http://host") as client:
                        visible = await client.get(snapshot_url, headers=headers)
                        self.assertEqual(200, visible.status_code, visible.text)
                        cards = visible.json()["data"]["cards"]
                        self.assertEqual(matching, [card for card in cards if card["payload"].get("type") == "report"])
                        self.assertNotIn("must-not-be-stored", visible.text)

                        # A divergent digest for an already committed revision must not replace it.
                        plans["p1"]["confirmation"]["reports"] = [{"revision": 1, "digest": "e" * 64}]
                        async with asyncio.timeout(4):
                            while True:
                                conflict = await client.get(snapshot_url, headers=headers)
                                if conflict.status_code != 200 or not any(
                                    card["payload"].get("type") == "report" for card in conflict.json()["data"]["cards"]
                                ):
                                    break
                                await asyncio.sleep(0.02)
                        self.assertNotIn("e" * 64, conflict.text)
                        await asyncio.sleep(0.6)
                        self.assertEqual(published, snapshot("original"))
                        plans["p1"]["confirmation"]["reports"] = [{"revision": 1, "digest": "c" * 64}]
                        finance = {"memberId": "m-2-finance", "attempt": 1, "requestId": "request-2",
                                   "role": "bill-of-quantities"}
                        plans["p2"]["confirmation"]["supplementRequests"] = [dict(finance, private="do-not-store")]
                        plans["p3"]["confirmation"]["supplementRequests"] = [
                            dict(finance, memberId="m-3-finance", requestId="other-run"),
                        ]

                        def requests(view):
                            return [card for card in view["cards"] if card["payload"].get("type") == "supplement-request"]

                        # A chat-independent consumer projects a late request into the original session.
                        async with asyncio.timeout(5):
                            while not requests(snapshot("original")):
                                await asyncio.sleep(0.02)
                        durable = snapshot("original")
                        waiting, = requests(durable)
                        self.assertRegex(waiting["entity_id"], r"^supplement-[0-9a-f]{64}$")
                        self.assertEqual({
                            "type": "supplement-request", "messageId": plans["p2"]["confirmation"]["messageId"],
                            "planId": "p2", "planRev": 2, "runId": "run-2", **finance,
                        }, waiting["payload"])
                        available = await client.get(snapshot_url, headers=headers)
                        self.assertEqual(200, available.status_code, available.text)
                        self.assertEqual([waiting], requests(available.json()["data"]))
                        self.assertFalse(requests(snapshot("other")))
                        self.assertNotIn("do-not-store", available.text)
                        self.assertEqual(published["highSequence"] + 1, durable["highSequence"])
                        await asyncio.sleep(0.65)
                        self.assertEqual(durable, snapshot("original"))

                        plans["p2"]["confirmation"]["supplementRequests"] = []
                        closed = await client.get(snapshot_url, headers=headers)
                        self.assertEqual(200, closed.status_code, closed.text)
                        self.assertFalse(requests(closed.json()["data"]))
                        self.assertEqual([waiting], requests(snapshot("original")))

                        decision = dict(finance, submissionId="requires-owner-1", materialId="S1", version=1)
                        plans["p2"]["confirmation"]["supplementDecisions"] = [dict(decision, private="draft-internal")]
                        plans["p3"]["confirmation"]["supplementDecisions"] = [
                            dict(decision, memberId="m-3-finance", submissionId="foreign-submission"),
                        ]

                        def decisions(view):
                            return [card for card in view["cards"] if card["payload"].get("type") == "supplement-decision"]

                        async with asyncio.timeout(5):
                            while not decisions(snapshot("original")):
                                await asyncio.sleep(0.02)
                        saved = snapshot("original")
                        pending, = decisions(saved)
                        self.assertRegex(pending["entity_id"], r"^supplement-decision-[0-9a-f]{64}$")
                        self.assertEqual({
                            "type": "supplement-decision", "messageId": plans["p2"]["confirmation"]["messageId"],
                            "planId": "p2", "planRev": 2, "runId": "run-2", **decision,
                        }, pending["payload"])
                        current = await client.get(snapshot_url, headers=headers)
                        self.assertEqual(200, current.status_code, current.text)
                        self.assertEqual([pending], decisions(current.json()["data"]))
                        self.assertFalse(decisions(snapshot("other")))
                        self.assertNotIn("draft-internal", current.text)
                        await asyncio.sleep(0.65)
                        self.assertEqual(saved, snapshot("original"))
                        plans["p2"]["confirmation"]["supplementDecisions"] = []
                        decided = await client.get(snapshot_url, headers=headers)
                        self.assertEqual(200, decided.status_code, decided.text)
                        self.assertFalse(decisions(decided.json()["data"]))
                        self.assertEqual([pending], decisions(snapshot("original")))

                        unauthorized.add("p1")
                        self.assertEqual(404, (await client.get(snapshot_url, headers=headers)).status_code)
