"""Crash and replay tests for WorkSwarm's native contract review commands."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from jiuwenswarm.server.runtime.session.contract_review_commands import (
    ContractReviewCommandStore,
    SubmissionConflict,
)


class NativeCommandStoreTest(unittest.TestCase):
    def test_committed_chat_message_survives_process_death_before_first_call(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "review.sqlite"
            committed = subprocess.run(
                [sys.executable, "-c", """
import os
from pathlib import Path
import sys
from jiuwenswarm.server.runtime.session.contract_review_commands import ContractReviewCommandStore
store = ContractReviewCommandStore(Path(sys.argv[1]))
store.submit('desktop', 'owner', 'source-session', 'send-001', 'intake',
             {'content': '核对第二期付款', 'files': ['contract-pdf']}, {'project': 'bridge'})
os._exit(77)
""", str(database)],
                env=os.environ.copy(), capture_output=True, text=True, check=False, timeout=15,
            )
            self.assertEqual(77, committed.returncode, committed.stderr)
            restarted = ContractReviewCommandStore(database)
            command = restarted.claim(now=10, lease_seconds=5)
            self.assertIsNotNone(command)
            self.assertEqual("send-001", command.submission_key)
            self.assertEqual("source-session", command.session_id)
            self.assertEqual({"content": "核对第二期付款", "files": ["contract-pdf"]}, command.message)
            self.assertEqual({"project": "bridge"}, command.target)
            self.assertIsNone(restarted.claim(now=10, lease_seconds=5))
            recovered = ContractReviewCommandStore(database).claim(now=16, lease_seconds=5)
            self.assertEqual(command.message_id, recovered.message_id)
            self.assertEqual(command.target, recovered.target)
            self.assertNotEqual(command.lease_token, recovered.lease_token)
            self.assertFalse(restarted.complete(command.message_id, command.lease_token, {"intakeId": "old"}, now=16))
            self.assertTrue(restarted.complete(recovered.message_id, recovered.lease_token, {"intakeId": "i1"}, now=16))
            self.assertIsNone(restarted.claim(now=22, lease_seconds=5))
            original = restarted.submit("desktop", "owner", "source-session", "send-001", "intake",
                                        command.message, command.target)
            self.assertEqual(command.message_id, original.message_id)
            self.assertEqual({"intakeId": "i1"}, original.receipt)

    def test_same_key_preserves_resolved_supplement_target_and_scopes_actor_and_session(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ContractReviewCommandStore(Path(directory) / "review.sqlite")
            message = {"content": "补进度表", "files": ["schedule-pdf"], "replyTo": "card-1"}
            target = {"project": "bridge", "runId": "r1", "memberId": "m1", "attempt": 1, "requestId": "s1"}
            original = store.submit("desktop", "owner", "chat-a", "one", "supplement", message, target)
            changed = dict(target, runId="r2")
            with self.assertRaises(SubmissionConflict):
                store.submit("desktop", "owner", "chat-a", "one", "supplement", message, changed)
            with self.assertRaises(SubmissionConflict):
                store.submit("desktop", "owner", "chat-a", "one", "intake", message, target)
            self.assertNotEqual(original.message_id,
                                store.submit("desktop", "owner", "chat-b", "one", "supplement", message, changed).message_id)
            self.assertNotEqual(original.message_id,
                                store.submit("desktop", "another", "chat-a", "one", "supplement", message, target).message_id)
            self.assertEqual(target, store.claim(now=10, lease_seconds=5).target)


    def test_parallel_submitters_and_claimants_share_one_durable_message(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "review.sqlite"
            message = {"files": ["pdf"], "content": "审查合同"}
            target = {"project": "bridge"}

            def submit(_):
                return ContractReviewCommandStore(path).submit(
                    "desktop", "owner", "chat", "one", "intake", message, target
                )

            def claim(_):
                return ContractReviewCommandStore(path).claim(now=10, lease_seconds=5)

            with ThreadPoolExecutor(max_workers=4) as pool:
                submitted = list(pool.map(submit, range(8)))
                claimed = [command for command in pool.map(claim, range(8)) if command is not None]
            self.assertEqual(1, len({command.message_id for command in submitted}))
            self.assertEqual(1, len(claimed))
            self.assertEqual(submitted[0].message_id, claimed[0].message_id)
            store = ContractReviewCommandStore(path)
            self.assertFalse(store.complete(claimed[0].message_id, claimed[0].lease_token, {"intakeId": "late"}, now=16))
