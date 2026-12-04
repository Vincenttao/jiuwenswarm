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
