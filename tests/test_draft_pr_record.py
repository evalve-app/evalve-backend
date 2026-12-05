"""The report on the Draft PR of a `passed` Loop (sc-678): the route `PUT /v1/loops/{loop_id}/draft-pr`
and `draft_pr` in the Loop status. The backend checks only the form of a report and makes no call to GitHub.

The tests use the v1 routes, the real Loop steps, the fake Kitaru and the memory store.
"""

import unittest
from uuid import uuid4

from fake_kitaru import AGENT_VERSION_ID
from test_steps import LOOPS, OWNER, SESSION, TEAMMATE, StepsTest

COMMIT = "0123456789abcdef0123456789abcdef01234567"
HEAD = "89abcdef0123456789abcdef0123456789abcdef"
URL = "https://github.com/acme/support-agent/pull/12"
NOT_CREATED = {"state": "not_created", "reason": "The Winner changed only the model."}
FAILED = {"state": "failed", "reason": "The push was refused."}
NULL_FIELDS = {"reason": None, "branch": None, "commit": None, "url": None}
NOT_PASSED = {"detail": "The Loop is not `passed`. Only a `passed` Loop gets a draft PR."}
NOT_ASKED = {"detail": "The Loop did not ask for a draft PR at its start."}
ONLY_OWNER = {"detail": "Only a Bearer credential of the Loop owner can record the result of the draft PR. "
                        "Use the Evalve MCP."}


class DraftPrRecordTest(StepsTest):
    def setUp(self):
        super().setUp()
        self.kitaru.agent_versions[AGENT_VERSION_ID]["run_spec"]["env"]["EVALVE_COMMIT"] = COMMIT

    def confirming(self, **settings) -> str:
        """Return a Loop whose Experiment 1 is at the target and waits for its Confirmation. Each Loop has
        its own Idempotency-Key, so one test can have two Loops."""
        loop_id = self.waiting_for_a_change(key=str(uuid4()), **{"draft_pr": True} | settings)
        self.assertEqual(self.propose(loop_id).status_code, 201)
        for _ in range(2):
            self.finish("pass")
            self.status(loop_id)
        return loop_id

    def passed(self, **settings) -> str:
        loop_id = self.confirming(**settings)
        for _ in range(2):
            self.finish("pass")
            self.status(loop_id)
        self.assertEqual(self.end(loop_id), ("completed", "passed"))
        return loop_id

    def opened(self, loop_id) -> dict:
        return {"state": "opened", "branch": f"evalve-loop-{loop_id}", "commit": HEAD, "url": URL}

    def record(self, loop_id, body, headers=OWNER):
        return self.api.put(f"{LOOPS}/{loop_id}/draft-pr", headers=headers, json=body)

    def refused(self, loop_id, body, headers=OWNER) -> tuple:
        reply = self.record(loop_id, body, headers)
        return reply.status_code, reply.json()

    def test_a_passed_loop_has_no_draft_pr_record_before_a_report(self):
        self.assertIsNone(self.status(self.passed())["draft_pr"])

    def test_the_loop_owner_records_each_state_and_the_status_returns_the_record(self):
        for name in ("opened", "not_created", "failed"):
            with self.subTest(name):
                loop_id = self.passed(name=f"Loop {name}")
                body = {"opened": self.opened(loop_id), "not_created": NOT_CREATED, "failed": FAILED}[name]
                reply = self.record(loop_id, body)
                self.assertEqual(reply.status_code, 200, reply.text)
                for detail in (reply.json(), self.status(loop_id), self.status(loop_id, TEAMMATE)):
                    self.assertEqual(detail["draft_pr"], NULL_FIELDS | body)
                    self.assertEqual((detail["loop_id"], detail["status"], detail["outcome"]),
                                     (loop_id, "completed", "passed"))
                self.assertEqual(self.stored(loop_id)["draft_pr"], body)

    def test_a_report_makes_no_call_to_kitaru_apart_from_the_identity_check(self):
        loop_id = self.passed()
        mark = len(self.kitaru.requests)
        self.assertEqual(self.record(loop_id, NOT_CREATED).status_code, 200)
        self.assertEqual([request.url.path for request in self.kitaru.requests[mark:]], ["/api/v1/accounts/me"])

    def test_a_running_loop_refuses_a_report_also_when_it_waits_for_its_confirmation(self):
        loop_id = self.started(draft_pr=True)
        self.assertEqual(self.refused(loop_id, NOT_CREATED), (409, NOT_PASSED))
        loop_id = self.confirming(name="At the target")
        detail = self.status(loop_id)
        self.assertEqual((detail["status"], detail["experiments"][1]["state"]), ("running", "confirming"))
        self.assertEqual(self.refused(loop_id, self.opened(loop_id)), (409, NOT_PASSED))
        self.assertIsNone(self.status(loop_id)["draft_pr"])

    def test_a_loop_with_a_different_outcome_refuses_a_report(self):
        loop_id = self.started(draft_pr=True)
        for _ in range(2):
            self.finish("pass")
            self.status(loop_id)
        self.assertEqual(self.end(loop_id), ("completed", "already_passing"))
        self.assertEqual(self.refused(loop_id, NOT_CREATED), (409, NOT_PASSED))
        cancelled = self.started(key=str(uuid4()), draft_pr=True, name="Cancelled")
        self.assertEqual(self.api.post(f"{LOOPS}/{cancelled}/cancel", headers=OWNER).status_code, 200)
        self.assertEqual(self.refused(cancelled, NOT_CREATED), (409, NOT_PASSED))

    def test_a_passed_loop_that_did_not_ask_for_a_draft_pr_refuses_a_report(self):
        loop_id = self.passed(draft_pr=False)
        self.assertEqual(self.refused(loop_id, self.opened(loop_id)), (409, NOT_ASKED))
        self.assertIsNone(self.status(loop_id)["draft_pr"])

    def test_an_opened_report_with_a_wrong_branch_commit_or_url_is_refused(self):
        loop_id = self.passed()
        wrong = {
            "branch": ["evalve-loop", f"evalve-loop-{loop_id}-2", f"Evalve-loop-{loop_id}", "main", "", None],
            "commit": [HEAD[:-1], HEAD + "0", "g" * 40, HEAD + "\n", "", 7, None],
            "url": [URL.replace("https", "http"), URL + "/files", URL + "?w=1", URL.replace("/pull/", "/issues/"),
                    "https://github.com/acme/pull/12", "https://gitlab.com/acme/support-agent/pull/12",
                    "https://github.com.example.test/acme/support-agent/pull/12",
                    "https://github.com/acme/../pull/12", "https://github.com/../support-agent/pull/12",
                    "https://github.com/acme/./pull/12", "https://github.com/acme/.../pull/12",
                    "https://github.com/acme/support-agent/pull/0", "https://github.com/acme/support-agent/pull/x",
                    URL + "\n", "", None],
        }
        for field, values in wrong.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    body = self.opened(loop_id) | {field: value}
                    if value is None:
                        del body[field]
                    self.assertEqual(self.record(loop_id, body).status_code, 422)
        self.assertIsNone(self.status(loop_id)["draft_pr"])

    def test_the_refusal_of_a_wrong_branch_names_the_branch_of_the_loop(self):
        loop_id = self.passed()
        self.assertEqual(self.refused(loop_id, self.opened(loop_id) | {"branch": "main"}), (422, {
            "detail": f"The branch of the draft PR of this Loop is `evalve-loop-{loop_id}`."}))

    def test_an_opened_report_with_a_reason_or_an_unknown_field_is_refused(self):
        loop_id = self.passed()
        self.assertEqual(self.refused(loop_id, self.opened(loop_id) | {"reason": "Done."}), (422, {
            "detail": "A report with the state `opened` needs `branch`, `commit` and `url`, and has no `reason`."}))
        self.assertEqual(self.record(loop_id, self.opened(loop_id) | {"title": "Evalve Loop"}).status_code, 422)
        self.assertEqual(self.record(loop_id, {"state": "merged", "reason": "Merged."}).status_code, 422)
        self.assertEqual(self.record(loop_id, {}).status_code, 422)

    def test_a_not_created_or_failed_report_with_no_reason_is_refused(self):
        loop_id = self.passed()
        for state in ("not_created", "failed"):
            for body in ({}, {"reason": ""}, {"reason": "  \n"}, {"reason": None}, {"reason": 7}):
                with self.subTest(state=state, body=body):
                    self.assertEqual(self.record(loop_id, {"state": state} | body).status_code, 422)
            self.assertEqual(self.refused(loop_id, {"state": state}), (422, {
                "detail": f"A report with the state `{state}` needs a `reason` that is not empty."}))
        self.assertIsNone(self.status(loop_id)["draft_pr"])

    def test_a_failed_report_can_name_the_branch_and_the_commit_that_it_made(self):
        loop_id = self.passed()
        body = FAILED | {"branch": f"evalve-loop-{loop_id}", "commit": HEAD}
        self.assertEqual(self.record(loop_id, body).status_code, 200)
        self.assertEqual(self.stored(loop_id)["draft_pr"], body)
        self.assertEqual(self.record(loop_id, FAILED | {"branch": "main"}).status_code, 422)
        self.assertEqual(self.record(loop_id, FAILED | {"commit": "abc"}).status_code, 422)

    def test_the_same_report_twice_is_accepted_twice_and_stored_once(self):
        loop_id = self.passed()
        for body in (FAILED, self.opened(loop_id)):
            first = self.record(loop_id, body)
            again = self.record(loop_id, body)
            self.assertEqual((first.status_code, again.status_code), (200, 200))
            self.assertEqual(again.json()["draft_pr"], first.json()["draft_pr"])
            self.assertEqual(again.json()["updated_at"], first.json()["updated_at"])
            self.assertEqual(self.stored(loop_id)["draft_pr"], body)

    def test_the_commit_is_stored_as_sent_and_the_same_commit_in_a_different_case_is_a_different_body(self):
        loop_id = self.passed()
        reply = self.record(loop_id, self.opened(loop_id) | {"commit": HEAD.upper()})
        self.assertEqual((reply.status_code, reply.json()["draft_pr"]["commit"]), (200, HEAD.upper()))
        self.assertEqual(self.record(loop_id, self.opened(loop_id)).status_code, 409)

    def test_a_body_that_is_not_json_from_a_caller_that_cannot_report_gets_403(self):
        loop_id = self.passed()
        url = f"{LOOPS}/{loop_id}/draft-pr"
        json_type = {"Content-Type": "application/json"}
        for headers in (TEAMMATE, SESSION):
            with self.subTest(headers=headers):
                reply = self.api.put(url, headers=headers | json_type, content=b'{"state": ')
                self.assertEqual((reply.status_code, reply.json()), (403, ONLY_OWNER))
        self.assertEqual(self.api.put(url, headers=OWNER | json_type, content=b'{"state": ').status_code, 422)
        self.assertEqual(self.api.put(url, headers=json_type, content=b'{"state": ').status_code, 401)
        missing = f"{LOOPS}/00000000-0000-4000-8000-000000000000/draft-pr"
        self.assertEqual(self.api.put(missing, headers=OWNER | json_type, content=b'{').status_code, 404)

    def test_a_json_body_that_is_not_utf8_gets_the_checks_of_a_body_that_is_not_json(self):
        loop_id = self.passed()
        url = f"{LOOPS}/{loop_id}/draft-pr"
        json_type = {"Content-Type": "application/json"}
        body = b'{"state": "failed", "reason": "\xff"}'
        for headers in (TEAMMATE, SESSION):
            with self.subTest(headers=headers):
                reply = self.api.put(url, headers=headers | json_type, content=body)
                self.assertEqual((reply.status_code, reply.json()), (403, ONLY_OWNER))
        reply = self.api.put(url, headers=OWNER | json_type, content=body)
        self.assertEqual((reply.status_code, reply.json()), (422, {"detail": "Invalid or missing input at body."}))
        self.assertEqual(self.api.put(url, headers=json_type, content=body).status_code, 401)
        missing = f"{LOOPS}/00000000-0000-4000-8000-000000000000/draft-pr"
        self.assertEqual(self.api.put(missing, headers=OWNER | json_type, content=body).status_code, 404)
        self.assertIsNone(self.status(loop_id)["draft_pr"])

    def test_a_passed_loop_that_was_stored_before_the_start_field_refuses_a_report(self):
        loop_id = self.passed()
        del self.store._loops[loop_id]["config"]["draft_pr"]
        self.assertEqual(self.refused(loop_id, NOT_CREATED), (409, NOT_ASKED))

    def test_a_report_with_a_wrong_form_from_a_caller_that_cannot_report_gets_403(self):
        loop_id = self.passed()
        for headers in (TEAMMATE, SESSION):
            for body in ({"state": "failed"}, {"state": "merged"}, {}, self.opened(loop_id) | {"commit": "abc"}):
                with self.subTest(headers=headers, body=body):
                    self.assertEqual(self.refused(loop_id, body, headers), (403, ONLY_OWNER))

    def test_a_report_with_a_wrong_form_for_a_loop_that_does_not_exist_is_not_found(self):
        missing = "00000000-0000-4000-8000-000000000000"
        self.assertEqual(self.refused(missing, {"state": "merged"}), (404, {"detail": "Loop not found."}))

    def test_a_reason_with_a_nul_character_is_refused(self):
        loop_id = self.passed()
        self.assertEqual(self.refused(loop_id, FAILED | {"reason": "The push\x00 was refused."}), (422, {
            "detail": "Invalid or missing input at body.reason."}))

    def test_a_reason_with_half_of_a_surrogate_pair_is_refused(self):
        # PostgreSQL refuses such a text in jsonb. The body model refuses each string that is not valid Unicode.
        loop_id = self.passed()
        for reason in (rb"\ud800", rb"The push \udc00 was refused."):
            with self.subTest(reason=reason):
                reply = self.api.put(f"{LOOPS}/{loop_id}/draft-pr", headers=OWNER | {"Content-Type": "application/json"},
                                     content=b'{"state": "failed", "reason": "' + reason + b'"}')
                self.assertEqual((reply.status_code, reply.json()), (422, {
                    "detail": "Invalid or missing input at body.reason."}))
        self.assertIsNone(self.status(loop_id)["draft_pr"])

    def test_a_report_with_a_null_field_is_the_same_as_a_report_without_the_field(self):
        loop_id = self.passed()
        self.assertEqual(self.record(loop_id, NOT_CREATED).status_code, 200)
        again = self.record(loop_id, NOT_CREATED | {"branch": None, "commit": None, "url": None})
        self.assertEqual((again.status_code, self.stored(loop_id)["draft_pr"]), (200, NOT_CREATED))

    def test_an_opened_report_accepts_a_repo_name_with_dots(self):
        loop_id = self.passed()
        url = "https://github.com/acme-inc/.github.io/pull/3"
        reply = self.record(loop_id, self.opened(loop_id) | {"url": url})
        self.assertEqual((reply.status_code, reply.json()["draft_pr"]["url"]), (200, url))

    def test_a_failed_record_is_replaced_by_an_opened_report(self):
        loop_id = self.passed()
        self.assertEqual(self.record(loop_id, FAILED).status_code, 200)
        self.assertEqual(self.record(loop_id, FAILED | {"reason": "No GitHub login."}).status_code, 200)
        reply = self.record(loop_id, self.opened(loop_id))
        self.assertEqual((reply.status_code, reply.json()["draft_pr"]), (200, NULL_FIELDS | self.opened(loop_id)))

    def test_an_opened_or_a_not_created_record_is_not_replaced_by_a_different_report(self):
        for state in ("opened", "not_created"):
            with self.subTest(state):
                loop_id = self.passed(name=f"Loop {state}")
                final = self.opened(loop_id) if state == "opened" else NOT_CREATED
                others = [FAILED, self.opened(loop_id) | {"url": URL[:-2] + "13"},
                          NOT_CREATED | {"reason": "A different reason."}]
                self.assertEqual(self.record(loop_id, final).status_code, 200)
                for other in others:
                    self.assertEqual(self.refused(loop_id, other), (409, {
                        "detail": f"The Loop already has a draft PR record with the state `{state}`. "
                                  "That record is final."}))
                detail = self.status(loop_id)
                self.assertEqual((detail["draft_pr"], detail["outcome"]), (NULL_FIELDS | final, "passed"))

    def test_a_different_account_and_a_dashboard_session_cannot_record_a_report(self):
        loop_id = self.passed()
        for headers in (TEAMMATE, SESSION):
            self.assertEqual(self.refused(loop_id, self.opened(loop_id), headers), (403, ONLY_OWNER))
        self.assertEqual(self.record(loop_id, NOT_CREATED, {}).status_code, 401)
        self.assertIsNone(self.status(loop_id)["draft_pr"])

    def test_a_report_for_a_loop_that_does_not_exist_is_not_found(self):
        missing = "00000000-0000-4000-8000-000000000000"
        self.assertEqual(self.refused(missing, NOT_CREATED), (404, {"detail": "Loop not found."}))


if __name__ == "__main__":
    unittest.main()
