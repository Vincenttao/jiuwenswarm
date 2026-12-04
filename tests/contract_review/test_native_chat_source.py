"""Source-session admission and PDF reads for WorkSwarm native chat review."""
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
import uuid
from unittest.mock import patch

from jiuwenswarm.common import utils
from jiuwenswarm.common.schema.message import ReqMethod
from jiuwenswarm.enterprise.tenant.tenant_context import TenantContext
from jiuwenswarm.server.runtime.session.contract_review_commands import ContractReviewCommandStore
from jiuwenswarm.server.runtime.session.contract_review_chat_source import admit_native_chat, open_native_upload


class NativeChatSourceTest(unittest.IsolatedAsyncioTestCase):
    async def test_ordinary_chat_passes_and_native_message_checks_source_owner_before_recording(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ContractReviewCommandStore(Path(directory) / "queue.sqlite")
            metadata = {"user_id": "owner", "project_id": "bridge"}
            request = SimpleNamespace(req_method=ReqMethod.CHAT_SEND, session_id="chat-a", user_id="owner",
                                      params={"query": "核对付款条款"})
            self.assertIsNone(await admit_native_chat(request, store, "desktop", lambda _: metadata))
            request.params["contract_review"] = {
                "submissionKey": "send-1",
                "files": [
                    {"fileRef": "pdf-1", "filename": "合同.pdf", "role": "contract"},
                    {"fileRef": "pdf-2", "filename": "计量.pdf", "role": "bill-of-quantities"},
                    {"fileRef": "pdf-3", "filename": "计划.pdf", "role": "schedule"},
                    {"fileRef": "pdf-4", "filename": "图纸.pdf", "role": "drawing"},
                ],
            }
            request.user_id = "another"
            with self.assertRaises(PermissionError):
                await admit_native_chat(request, store, "desktop", lambda _: metadata)
            self.assertIsNone(store.claim(now=10, lease_seconds=5))
            request.user_id = "owner"
            request.params["contract_review"]["project"] = "client-selected-project"
            first = await admit_native_chat(request, store, "desktop", lambda _: metadata)
            replay = await admit_native_chat(request, store, "desktop", lambda _: metadata)
            self.assertEqual(first.message_id, replay.message_id)
            self.assertEqual("bridge", first.target["project"])
            self.assertEqual("核对付款条款", first.message["content"])

    async def test_streams_real_session_upload_and_rejects_links_and_other_references(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.dict("os.environ", {"JIUWENSWARM_EDITION": "enterprise"}), \
                    patch.object(utils, "get_user_workspace_dir", lambda: root), \
                    TenantContext.scoped(utils.build_tenant_key("g", "b", "u")):
                session_id = "session-" + uuid.uuid4().hex
                uploads = utils.get_agent_sessions_dir() / session_id / "uploads"
                uploads.mkdir(parents=True)
                path = uploads / "合同.pdf"
                data = b"%PDF-1.7\n" + bytes(range(256)) * 3000
                path.write_bytes(data)
                command = SimpleNamespace(session_id=session_id, actor_id="u", message={
                    "files": [{"fileRef": "doc", "filename": path.name, "role": "contract"}],
                })
                stream = await open_native_upload(command, "doc")
                self.assertEqual(data, b"".join([chunk async for chunk in stream]))
                with self.assertRaises(PermissionError):
                    await open_native_upload(command, "../other.pdf")
                command.message["files"].append({"fileRef": "other", "filename": "../private.pdf", "role": "contract"})
                with self.assertRaises((ValueError, PermissionError)):
                    stream = await open_native_upload(command, "other")
                    _ = [chunk async for chunk in stream]
                path.unlink()
                private = root / "private.pdf"
                private.write_bytes(b"%PDF-1.7\nprivate")
                path.symlink_to(private)
                with self.assertRaises((OSError, PermissionError)):
                    stream = await open_native_upload(command, "doc")
                    _ = [chunk async for chunk in stream]
