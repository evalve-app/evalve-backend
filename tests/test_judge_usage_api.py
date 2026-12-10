"""Judge usage reports require a credential for the named evaluator task."""

import unittest
from uuid import uuid4

import httpx

from fake_kitaru import FakeKitaru
from helpers import TOKEN, FakeKitaru as MockKitaru, client
from memory_store import MemoryStore


ACCOUNT_CREDENTIAL = f"Bearer {TOKEN}"
TASK_CREDENTIAL = "Bearer evaluator-task-test-credential"
USAGE = {
    "call_id": "response-1", "provider": "openai", "model": "gpt-4.1",
    "input_tokens": 10, "cached_input_tokens": 2, "output_tokens": 3,
}


class JudgeUsageTest(unittest.TestCase):
    def setUp(self):
        self.kitaru = FakeKitaru(ACCOUNT_CREDENTIAL)
        self.store = MemoryStore()
        self.task = str(uuid4())
        self.kitaru.tasks[self.task] = {"id": self.task, "kind": "evaluator"}
        self.kitaru.task_credentials[TASK_CREDENTIAL] = self.task

    def report(self, usage=USAGE, credential=TASK_CREDENTIAL, task_id=None):
        headers = {"Authorization": credential} if credential else {}
        with client(self.kitaru, store=self.store) as api:
            return api.post(f"/evalve/v1/evaluator-tasks/{task_id or self.task}/usage", json=usage, headers=headers)

    def test_evaluator_can_report_and_repeat_a_call_without_overwriting_it(self):
        self.assertEqual(self.report().status_code, 204)
        self.assertEqual(self.report().status_code, 204)
        self.assertEqual(self.report(USAGE | {"input_tokens": 12}).status_code, 409)
        self.assertEqual(self.report(USAGE | {"call_id": "response-2", "input_tokens": 12}).status_code, 204)

    def test_account_credentials_and_missing_or_invalid_credentials_cannot_report(self):
        for credential in (ACCOUNT_CREDENTIAL, None, "Bearer invalid"):
            with self.subTest(credential=credential):
                self.assertEqual(self.report(credential=credential).status_code, 401)
        self.assertEqual(self.report(USAGE | {"input_tokens": 12}).status_code, 204)

    def test_evaluator_credential_cannot_report_for_another_task(self):
        other = str(uuid4())
        self.kitaru.tasks[other] = {"id": other, "kind": "evaluator"}
        self.assertEqual(self.report(task_id=other).status_code, 401)

    def test_agent_task_cannot_report_judge_usage(self):
        self.kitaru.tasks[self.task]["kind"] = "agent"
        self.assertEqual(self.report().status_code, 401)

    def test_unexpected_kitaru_denial_is_logged_without_the_response_or_credential(self):
        self.kitaru = MockKitaru(lambda _request: httpx.Response(403, json={"detail": "private-upstream-text"}))
        with self.assertLogs("evalve_backend.kitaru_api", "WARNING") as logged:
            reply = self.report()
        self.assertEqual(reply.status_code, 401)
        self.assertEqual(len(self.kitaru.requests), 1)
        self.assertEqual([entry.getMessage() for entry in logged.records], [
            "Kitaru returned an unexpected account denial while verifying a Judge usage report.",
        ])

    def test_verification_outage_is_retryable(self):
        self.kitaru.fail("GET", f"/api/v1/tasks/{self.task}", 503)
        self.assertEqual(self.report().status_code, 503)
        self.assertEqual(self.report(USAGE | {"input_tokens": 12}).status_code, 204)

    def test_invalid_report_does_not_echo_input(self):
        response = self.report(USAGE | {"cached_input_tokens": 11, "extra": "private-judge-input"})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json(), {"detail": "Invalid judge usage report."})
        self.assertEqual(self.report().status_code, 204)
