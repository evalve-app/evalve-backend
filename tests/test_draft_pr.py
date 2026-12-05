"""The opt-in to a draft PR at the start of a Loop (sc-677): the start field `draft_pr`, the refusal when
the pinned agent version records no commit, and `source_commit` and `agent_name` in the Loop status.

The tests use the v1 routes, the real Loop steps, the fake Kitaru and the memory store.
"""

import json
import unittest
from hashlib import sha256
from uuid import uuid4

from fake_kitaru import AGENT_NAME, AGENT_VERSION_ID
from test_steps import RUNS, StepsTest

COMMIT = "0123456789abcdef0123456789abcdef01234567"
NO_COMMIT = ("The agent version `agent-1@2` records no commit, so the Loop cannot get a draft PR. "
             "Build the agent version again with the tool `evalve_agent_build`.")


class DraftPrTest(StepsTest):
    def setUp(self):
        super().setUp()
        self.env = self.kitaru.agent_versions[AGENT_VERSION_ID]["run_spec"]["env"]

    def record_commit(self, value) -> None:
        """What the pinned agent version has in `EVALVE_COMMIT`. None is no value."""
        self.env.pop("EVALVE_COMMIT", None)
        if value is not None:
            self.env["EVALVE_COMMIT"] = value

    def test_a_start_with_no_draft_pr_stores_false(self):
        loop_id = self.started()
        self.assertIs(self.stored(loop_id)["config"]["draft_pr"], False)
        self.assertIs(self.status(loop_id)["setup"]["draft_pr"], False)

    def test_a_draft_pr_that_is_not_a_boolean_is_refused(self):
        for value in ("yes", 1, "true", 0, None):
            with self.subTest(value=value):
                self.assertEqual(self.start({"draft_pr": value}, key=str(uuid4())).status_code, 422)
        self.assertEqual(self.store.list_loops(None), [])

    def test_a_draft_pr_is_refused_before_any_run_when_the_agent_version_records_no_commit(self):
        values = {"no value": None, "39 characters": COMMIT[:-1], "41 characters": COMMIT + "0",
                  "not hexadecimal": "g" * 40, "a line break": COMMIT + "\n", "not a string": 7}
        for name, value in values.items():
            with self.subTest(name):
                self.record_commit(value)
                reply = self.start({"draft_pr": True}, key=str(uuid4()))
                self.assertEqual((reply.status_code, reply.json()), (422, {"detail": NO_COMMIT}))
        self.assertEqual(self.store.list_loops(None), [])
        self.assertEqual(self.kitaru.requests_to("POST", RUNS), [])
        self.assertEqual(self.kitaru.requests_to("POST", r"/api/v1/experiments"), [])

    def test_the_missing_commit_is_reported_before_a_missing_estimate_or_evaluator(self):
        self.kitaru.sessions["recorded-1"]["cost"] = None
        setup = {"draft_pr": True, "control_estimate_usd": None, "evaluators": [{"ref": "policy@4"}]}
        reply = self.start(setup)
        self.assertEqual((reply.status_code, reply.json()), (422, {"detail": NO_COMMIT}))

    def test_the_refusal_names_the_agent_version_as_the_setup_names_it(self):
        reply = self.start({"draft_pr": True, "agent_version": f"{AGENT_NAME}@2"})
        self.assertEqual(reply.status_code, 422)
        self.assertIn(f"`{AGENT_NAME}@2` records no commit", reply.json()["detail"])

    def test_an_agent_version_with_no_commit_starts_a_loop_with_no_draft_pr(self):
        for value in (None, "not-a-commit"):
            with self.subTest(value=value):
                self.record_commit(value)
                reply = self.start({"draft_pr": False, "name": f"Loop {value}"}, key=str(uuid4()))
                self.assertEqual(reply.status_code, 201, reply.text)
                status = self.status(reply.json()["loop_id"])
                self.assertIs(status["setup"]["draft_pr"], False)
                self.assertIsNone(status["source_commit"])
                self.assertEqual(status["agent_name"], AGENT_NAME)

    def test_a_draft_pr_with_a_recorded_commit_starts_the_loop_and_the_status_names_commit_and_agent(self):
        self.record_commit(COMMIT)
        reply = self.start({"draft_pr": True})
        self.assertEqual(reply.status_code, 201, reply.text)
        self.assertEqual(len(self.kitaru.requests_to("POST", RUNS)), 1)
        for body in (reply.json(), self.status(reply.json()["loop_id"])):
            self.assertIs(body["setup"]["draft_pr"], True)
            self.assertEqual((body["source_commit"], body["agent_name"]), (COMMIT, AGENT_NAME))

    def test_the_status_names_the_commit_of_a_loop_with_no_draft_pr(self):
        self.record_commit(COMMIT)
        self.assertEqual(self.status(self.started())["source_commit"], COMMIT)

    def test_a_loop_stored_before_the_field_is_read_with_no_draft_pr_no_commit_and_no_agent_name(self):
        self.record_commit(COMMIT)
        loop_id = self.started(draft_pr=True)
        stored = self.store._loops[loop_id]
        del stored["config"]["draft_pr"], stored["preflight"]["source_commit"], stored["preflight"]["agent_name"]
        status = self.status(loop_id)
        self.assertIs(status["setup"]["draft_pr"], False)
        self.assertIsNone(status["source_commit"])
        self.assertIsNone(status["agent_name"])

    def test_a_start_from_before_the_field_is_repeated_with_the_same_key(self):
        loop_id = self.started()
        # The hash that the backend stored for this start before it had the field `draft_pr`.
        old = {key: value for key, value in self.stored(loop_id)["config"].items() if key != "draft_pr"}
        old_hash = sha256(json.dumps(old, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.store._starts["account-1", "start"] = loop_id, old_hash
        repeat = self.start()
        self.assertEqual((repeat.status_code, repeat.json()["loop_id"]), (200, loop_id), repeat.text)
        self.assertEqual(self.start({"draft_pr": True}).status_code, 409)


if __name__ == "__main__":
    unittest.main()
