"""Judge usage reports require a credential for the named evaluator task."""

import unittest
from uuid import UUID, uuid4

import httpx

from evalve_backend.judge_usage_api import MAX_REPORT_BYTES, MAX_REPORT_CALLS
from fake_kitaru import FakeKitaru, fake_task_credential
from helpers import TOKEN, FakeKitaru as MockKitaru, client
from memory_store import MemoryStore


ACCOUNT_CREDENTIAL = f"Bearer {TOKEN}"
USAGE = {
    "call_id": "response-1", "provider": "openai", "model": "gpt-4.1",
    "input_tokens": 10, "cached_input_tokens": 2, "output_tokens": 3,
}


class JudgeUsageTest(unittest.TestCase):
    def setUp(self):
        self.kitaru = FakeKitaru(ACCOUNT_CREDENTIAL)
        self.store = MemoryStore()
        self.task = str(uuid4())
        self.kitaru.tasks[self.task] = {"id": self.task, "kind": "evaluator", "attempt": 1}
        self.credential = fake_task_credential(self.task, 1)
        self.kitaru.task_credentials[self.credential] = self.task

    def report(self, usage=USAGE, credential="task", task_id=None):
        if credential == "task":
            credential = self.credential
        headers = {"Authorization": credential} if credential else {}
        with client(self.kitaru, store=self.store) as api:
            calls = usage if isinstance(usage, list) else [usage]
            return api.post(f"/evalve/v1/evaluator-tasks/{task_id or self.task}/usage",
                            json={"calls": calls}, headers=headers)

    def test_evaluator_can_repeat_a_complete_report_without_overwriting_it(self):
        calls = [USAGE, USAGE | {"call_id": "response-2"}]
        self.assertEqual(self.report(calls).status_code, 204)
        self.assertEqual(self.report(calls[::-1]).status_code, 204)
        self.assertEqual(self.report().status_code, 409)
        self.assertEqual(self.report(USAGE | {"input_tokens": 12}).status_code, 409)

    def test_cache_writes_and_reads_must_fit_in_total_input(self):
        self.assertEqual(self.report(USAGE | {"cache_write_input_tokens": 9}).status_code, 422)
        self.assertEqual(self.report(USAGE | {"cache_write_input_tokens": 8}).status_code, 204)
        self.assertEqual(self.report(USAGE | {"cache_write_input_tokens": 7}).status_code, 409)

    def test_retry_with_zero_cache_writes_matches_a_report_stored_before_cache_writes(self):
        self.store.record_judge_usage(UUID(self.task), 1, [USAGE])
        self.assertEqual(self.report(USAGE | {"cache_write_input_tokens": 0}).status_code, 204)

    def test_one_hour_writes_are_a_subset_of_total_writes_and_part_of_report_identity(self):
        call = USAGE | {"cache_write_input_tokens": 8}
        self.assertEqual(self.report(call | {"cache_write_1h_input_tokens": 9}).status_code, 422)
        self.assertEqual(self.report(call).status_code, 204)
        self.assertEqual(self.report(call | {"cache_write_1h_input_tokens": 0}).status_code, 204)
        self.assertEqual(self.report(call | {"cache_write_1h_input_tokens": 3}).status_code, 409)

    def test_call_times_require_a_timezone_and_compare_by_instant_on_retry(self):
        self.assertEqual(self.report(USAGE | {"started_at": "2026-03-13T00:00:00"}).status_code, 422)
        self.assertEqual(self.report(USAGE | {"started_at": "2026-03-13T00:00:00Z"}).status_code, 204)
        self.assertEqual(self.report(USAGE | {"started_at": "2026-03-12T17:00:00-07:00"}).status_code, 204)
        self.assertEqual(self.report(USAGE | {"started_at": "2026-03-13T00:01:00Z"}).status_code, 409)

    def test_a_requeued_task_can_report_usage_only_for_its_current_attempt(self):
        self.assertEqual(self.report().status_code, 204)
        self.kitaru.tasks[self.task]["attempt"] = 2
        self.assertEqual(self.report().status_code, 401)
        new_credential = fake_task_credential(self.task, 2)
        self.kitaru.task_credentials[new_credential] = self.task
        self.assertEqual(self.report(USAGE | {"input_tokens": 12}, credential=new_credential).status_code, 204)
        self.assertEqual(len(self.store.judge_usage_for_tasks({UUID(self.task)})), 2)

    def test_a_report_with_one_invalid_call_persists_neither_call(self):
        calls = [USAGE, USAGE | {"call_id": "response-2", "cached_input_tokens": 11}]
        self.assertEqual(self.report(calls).status_code, 422)
        self.assertEqual(self.store.judge_usage_for_tasks({UUID(self.task)}), {})

    def test_call_limit_rejects_the_complete_report(self):
        calls = [USAGE | {"call_id": f"response-{index}"} for index in range(MAX_REPORT_CALLS + 1)]
        self.assertEqual(self.report(calls).status_code, 422)
        self.assertEqual(self.store.judge_usage_for_tasks({UUID(self.task)}), {})
        self.assertEqual(self.report(calls[:-1]).status_code, 204)

    def test_body_limit_applies_without_content_length_before_json_validation(self):
        with client(self.kitaru, store=self.store) as api:
            response = api.post(f"/evalve/v1/evaluator-tasks/{self.task}/usage",
                                content=iter((b" " * MAX_REPORT_BYTES, b"!")),
                                headers={"Authorization": self.credential, "Content-Type": "application/json"})
        self.assertNotIn("content-length", response.request.headers)
        self.assertEqual(response.status_code, 413, response.text)
        self.assertEqual(self.store.judge_usage_for_tasks({UUID(self.task)}), {})
        self.assertEqual(self.report().status_code, 204)

    def test_each_call_in_a_report_has_a_distinct_id(self):
        self.assertEqual(self.report([USAGE, USAGE]).status_code, 422)
        self.assertEqual(self.report().status_code, 204)

    def test_account_credentials_and_missing_or_invalid_credentials_cannot_report(self):
        for credential in (ACCOUNT_CREDENTIAL, None, "Bearer invalid"):
            with self.subTest(credential=credential):
                self.assertEqual(self.report(credential=credential).status_code, 401)
        self.assertEqual(self.report(USAGE | {"input_tokens": 12}).status_code, 204)

    def test_unauthorized_reports_are_rejected_without_reading_the_body(self):
        read = []

        def body(content: bytes):
            read.append(True)
            yield content

        with client(self.kitaru, store=self.store) as api:
            for credential in (None, "Bearer invalid", ACCOUNT_CREDENTIAL):
                for content in (b"{", b"x" * (MAX_REPORT_BYTES + 1)):
                    with self.subTest(credential=credential, size=len(content)):
                        headers = {"Content-Type": "application/json"}
                        if credential:
                            headers["Authorization"] = credential
                        response = api.post(f"/evalve/v1/evaluator-tasks/{self.task}/usage",
                                            content=body(content), headers=headers)
                        self.assertEqual(response.status_code, 401, response.text)
                        self.assertEqual(response.headers["WWW-Authenticate"], "Bearer")
        self.assertEqual(read, [])
        self.assertEqual(self.store.judge_usage_for_tasks({UUID(self.task)}), {})

    def test_evaluator_credential_is_verified_only_once_per_report(self):
        self.assertEqual(self.report().status_code, 204)
        self.assertEqual(len(self.kitaru.requests_to("GET", f"/api/v1/tasks/{self.task}")), 1)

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
