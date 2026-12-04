"""Native supplement consumer keeps the original expert occurrence through retries."""

import json
from pathlib import Path

import httpx
import pytest

from jiuwenswarm.server.runtime.session.contract_review_commands import ContractReviewCommandStore


@pytest.mark.asyncio
@pytest.mark.parametrize(("lose_upload_response", "usage", "final_usage"), [
    (True, "attachment", "attachment"),
    (False, "attachment", "attachment"),
    (True, "pending", "revision"),
])
async def test_recovers_committed_upload_after_the_current_request_disappears(
    tmp_path: Path, lose_upload_response: bool, usage: str, final_usage: str,
):
    from jiuwenswarm.server.runtime.session.contract_review_supplement_runner import NativeSupplementRunner

    path = tmp_path / "contract_review_commands.sqlite"
    store = ContractReviewCommandStore(path)
    origin = store.submit("desktop", "alice", "original", "original-intake", "intake",
                          {"content": "核对付款", "files": []}, {"project": "bridge"})
    intake = store.claim(now=1, lease_seconds=4)
    assert store.complete(origin.message_id, intake.lease_token,
                          {"intakeId": "i1", "planId": "p1", "rev": 1, "digest": "a" * 64}, now=2)
    source = store.read_scoped(path, host_id="desktop", actor_id="alice", session_id="original",
                               message_id=origin.message_id)
    roster = [{"memberId": "finance-1", "specialty": "finance", "expert": "finance-v1"},
              {"memberId": "legal-1", "specialty": "legal", "expert": "legal-v1"}]
    assert store.import_native_confirmation(source, "run-1", roster, plan_rev=2)
    requested = {"memberId": "finance-1", "attempt": 1, "requestId": "req-1", "role": "schedule"}
    target = {"project": "bridge", "replyTo": "supplement-" + "b" * 64, "sourceMessageId": origin.message_id,
              "planId": "p1", "planRev": 2, "runId": "run-1", **requested}
    file_ref = "c" * 64
    message = {"content": "补交进度表", "usageDecision": usage,
               "files": [{"fileRef": file_ref, "filename": f"review-{file_ref}.pdf", "role": "schedule"}]}
    command = store.submit("desktop", "alice", "original", "supp-1", "supplement", message, target)
    pdf = b"%PDF-1.7\nsource session schedule"
    receipt = {"submissionId": "accepted-1", "usageDecision": final_usage}
    if final_usage == "attachment":
        receipt["operationKey"] = "same-task-resume"
    committed = False
    stale_message_id = None
    body_reads = 0
    calls = []

    async def authorize(record):
        assert record.actor_id == "alice"
        assert record.session_id == "original"
        return "scoped-signature"

    async def open_file(record, ref):
        nonlocal body_reads
        assert record == command or record.message_id == command.message_id
        assert ref == file_ref
        body_reads += 1

        async def chunks():
            yield pdf[:8]
            yield pdf[8:]

        return chunks()

    async def upstream(request):
        nonlocal committed
        assert request.headers["authorization"] == "Bearer scoped-signature"
        assert request.url.host == "review.test"
        path = request.url.path.removeprefix("/v1/projects/bridge")
        calls.append((request.method, path))
        if path == "/plans/p1":
            return httpx.Response(200, json={
                "intakeId": "i1", "planId": "p1", "project": "bridge", "rev": 2, "digest": "a" * 64,
                "runId": "run-1", "confirmation": {
                    "hostInstance": "desktop", "sessionId": "original", "messageId": origin.message_id,
                    "runId": "run-1", "members": roster, "supplementRequests": [] if committed else [requested],
                },
            })
        if path.startswith("/members/finance-1/supplements/receipts/"):
            assert dict(request.url.params) == {"attempt": "1", "requestId": "req-1"}
            if stale_message_id is not None and path.endswith("/" + stale_message_id):
                return httpx.Response(404)
            assert path.endswith("/" + command.message_id)
            return httpx.Response(200, json=receipt) if committed else httpx.Response(404)
        if path == "/upload-tickets":
            assert json.loads(await request.aread()) == {
                "action": "supplement", "member": "finance-1", "request_id": command.message_id,
            }
            return httpx.Response(201, json={"token": "scope-one", "uploadUrl": "/untrusted-do-not-follow"})
        assert path == "/members/finance-1/supplements" and request.method == "POST"
        assert not committed
        assert request.headers["idempotency-key"] == command.message_id
        assert request.headers["x-upload-ticket"] == "scope-one"
        assert request.headers["x-expert-attempt"] == "1"
        assert request.headers["x-supplement-request"] == "req-1"
        assert request.headers["x-material-role"] == "schedule"
        assert request.headers["x-usage-decision"] == usage
        assert request.headers["content-type"].startswith("multipart/form-data; boundary=")
        assert b'Content-Disposition: form-data; name="file";' in await request.aread()
        assert pdf in (await request.aread())
        committed = True
        return (
            httpx.Response(503, json={"private": "simulated response loss after commit"})
            if lose_upload_response else httpx.Response(202, json=receipt)
        )

    async with httpx.AsyncClient(base_url="http://review.test", transport=httpx.MockTransport(upstream)) as client:
        runner = NativeSupplementRunner(store, client, authorize, open_file)
        if lose_upload_response:
            with pytest.raises(httpx.HTTPStatusError) as lost:
                await runner.run_once(now=10, lease_seconds=1, host_id="desktop")
            assert lost.value.response.status_code == 503
            assert committed
            queued = store.read_scoped(path, host_id="desktop", actor_id="alice", session_id="original",
                                       message_id=command.message_id)
            assert queued.receipt is None
            assert not await runner.run_once(now=10.5, lease_seconds=1, host_id="desktop")
            assert await runner.run_once(now=12, lease_seconds=1, host_id="desktop")
        else:
            assert await runner.run_once(now=10, lease_seconds=1, host_id="desktop")
        completed = store.read_scoped(path, host_id="desktop", actor_id="alice", session_id="original",
                                      message_id=command.message_id)
        assert completed.receipt == receipt
        assert not await runner.run_once(now=13, lease_seconds=1, host_id="desktop")
        assert calls.count(("POST", "/members/finance-1/supplements")) == 1
        assert calls.count(("POST", "/upload-tickets")) == 1
        assert body_reads == 1

        stale = store.submit("desktop", "alice", "original", "supp-stale", "supplement", message, target)
        stale_message_id = stale.message_id
        assert await runner.run_once(now=14, lease_seconds=1, host_id="desktop")
        rejected = store.read_scoped(path, host_id="desktop", actor_id="alice", session_id="original",
                                     message_id=stale.message_id)
        assert rejected.receipt == {"code": "SUPPLEMENT_STALE"}
        assert calls.count(("POST", "/members/finance-1/supplements")) == 1
        assert calls.count(("POST", "/upload-tickets")) == 1
        assert body_reads == 1
