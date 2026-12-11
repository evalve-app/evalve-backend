"""The Provisional results of the open Run in the Loop status (ADR 0014, sc-730).

Each test goes through the v1 routes with the real Loop steps, the fake Kitaru and the memory store. The
test plays Kitaru by adding the Replays of a run that is still running.
"""

from test_steps import LOOPS, ME, OWNER, SESSION, TEAMMATE, TWO_EVALUATORS, StepsTest

PASS = {"passed": True, "n_a": False, "counts": True}
FIRST = {"session_id": "recorded-1", "result": "pass", "evaluations": {"policy@1": PASS}}
SECOND = {"session_id": "recorded-2", "result": "pass", "evaluations": {"policy@1": PASS}}


class ProvisionalResultsTest(StepsTest):
    def add_replay(self, index, **options) -> str:
        return self.kitaru.add_replay(self.latest_run(), index, **options)

    def newest_run(self, loop_id, headers=OWNER) -> dict:
        """The newest Run of the Loop, from a status call."""
        return self.status(loop_id, headers)["experiments"][-1]["runs"][-1]

    def provisional(self, loop_id, headers=OWNER):
        return self.newest_run(loop_id, headers)["provisional"]

    def test_an_open_run_has_no_provisional_results_before_the_first_read_and_an_empty_list_after_it(self):
        reply = self.start()
        self.assertIsNone(reply.json()["experiments"][0]["runs"][0]["provisional"])
        self.assertEqual(self.provisional(reply.json()["loop_id"]), [])

    def test_a_scored_session_has_a_provisional_result_while_the_other_session_has_none(self):
        loop_id = self.started()
        self.add_replay(1, results={"policy": [False]})
        failed = {"session_id": "recorded-2", "result": "fail",
                  "evaluations": {"policy@1": {"passed": False, "n_a": False, "counts": True}}}
        run = self.newest_run(loop_id)
        self.assertEqual(run["provisional"], [failed])
        self.assertEqual((run["result"], run["collected_at"]), (None, None))

    def test_each_session_has_a_provisional_result_in_cohort_order_while_the_run_is_not_terminal(self):
        loop_id = self.started()
        self.add_replay(1)
        self.add_replay(0)
        detail = self.status(loop_id)
        run = detail["experiments"][0]["runs"][0]
        self.assertEqual(run["provisional"], [FIRST, SECOND])
        # The run is still running in Kitaru, so the Run is not collected.
        self.assertEqual((run["result"], detail["next"]["action"]), (None, "collect"))

    def test_a_session_with_no_result_from_one_evaluator_has_no_provisional_result(self):
        loop_id = self.started(**TWO_EVALUATORS)
        self.add_replay(0, results={"tone": []})
        self.assertEqual(self.provisional(loop_id), [])

    def test_a_session_with_a_failed_replay_has_no_provisional_result(self):
        loop_id = self.started()
        self.add_replay(0, status="failed")
        self.assertEqual(self.provisional(loop_id), [])

    def test_a_session_whose_replay_is_still_running_has_no_provisional_result(self):
        # In the check sc-728, a session had each evaluation while its Replay was not `completed` yet.
        loop_id = self.started()
        self.add_replay(0, status="running")
        self.assertEqual(self.provisional(loop_id), [])

    def test_a_session_whose_result_session_has_an_error_has_no_provisional_result(self):
        loop_id = self.started()
        self.add_replay(0, session_error="The agent raised an error.")
        self.assertEqual(self.provisional(loop_id), [])

    def test_a_session_with_two_replays_has_no_provisional_result(self):
        loop_id = self.started()
        self.add_replay(0)
        self.add_replay(1)
        self.assertEqual(self.provisional(loop_id), [FIRST, SECOND])
        self.add_replay(0)
        self.assertEqual(self.provisional(loop_id), [SECOND])

    def test_an_n_a_in_a_control_run_does_not_count_in_the_provisional_result(self):
        loop_id = self.started(**TWO_EVALUATORS)
        self.add_replay(0, results={"tone": [None]})
        self.add_replay(1, results={"policy": [None], "tone": [None]})
        n_a = {"passed": None, "n_a": True, "counts": False}
        self.assertEqual(self.provisional(loop_id), [
            {"session_id": "recorded-1", "result": "pass", "evaluations": {"policy@1": PASS, "tone@1": n_a}},
            {"session_id": "recorded-2", "result": "not_counted", "evaluations": {"policy@1": n_a, "tone@1": n_a}},
        ])

    def test_an_n_a_after_the_control_experiment_is_a_fail_in_the_provisional_result(self):
        loop_id = self.started(**TWO_EVALUATORS, target="0.9")
        for _ in range(2):
            # The first session fails in each Control Run, so each evaluator applies and the Loop asks for a change.
            self.finish("fail")
            self.status(loop_id)
        self.assertEqual(self.propose(loop_id).status_code, 201)
        self.add_replay(0, results={"tone": [None]})
        self.assertEqual(self.provisional(loop_id), [{
            "session_id": "recorded-1", "result": "fail",
            "evaluations": {"policy@1": PASS, "tone@1": {"passed": None, "n_a": True, "counts": True}},
        }])

    def test_a_kitaru_error_during_the_read_gives_the_status_with_the_stored_provisional_results(self):
        loop_id = self.started()
        self.add_replay(0)
        self.assertEqual(self.provisional(loop_id), [FIRST])
        self.add_replay(1)
        self.kitaru.fail("GET", "/api/v1/evaluations", 503)
        with self.assertLogs("evalve_backend.steps", "WARNING") as logs:
            self.assertEqual(self.provisional(loop_id), [FIRST])
        self.assertEqual(logs.output, [
            f"WARNING:evalve_backend.steps:Could not read the Provisional results of Loop {loop_id} (KitaruTransient).",
        ])
        self.assertEqual(self.provisional(loop_id), [FIRST, SECOND])

    def test_an_error_in_the_rules_gives_the_status_with_the_stored_provisional_results(self):
        loop_id = self.started()
        self.add_replay(0)
        self.assertEqual(self.provisional(loop_id), [FIRST])
        # A replay row that the rules cannot read: Kitaru always gives a replay its status.
        del self.kitaru.replays[self.add_replay(1)]["status"]
        with self.assertLogs("evalve_backend.steps", "WARNING") as logs:
            self.assertEqual(self.provisional(loop_id), [FIRST])
        self.assertEqual(logs.output, [
            f"WARNING:evalve_backend.steps:Could not read the Provisional results of Loop {loop_id} (KeyError).",
        ])

    def test_the_collect_of_a_run_clears_its_provisional_results(self):
        loop_id = self.started()
        self.add_replay(0)
        self.add_replay(1)
        self.assertEqual(self.provisional(loop_id), [FIRST, SECOND])
        self.finish()
        collected = self.status(loop_id)["experiments"][0]["runs"][0]
        self.assertEqual((collected["result"]["outcome"], collected["result"]["passed"]), ("complete", 2))
        self.assertIsNone(collected["provisional"])

    def test_a_cancel_of_a_loop_with_an_open_run_clears_its_provisional_results(self):
        loop_id = self.started()
        self.add_replay(0)
        self.assertEqual(self.provisional(loop_id), [FIRST])
        reply = self.api.post(f"{LOOPS}/{loop_id}/cancel", headers=OWNER)
        self.assertEqual((reply.status_code, reply.json()["status"]), (200, "cancelled"))
        run = self.newest_run(loop_id)
        self.assertEqual((run["result"], run["provisional"]), (None, None))

    def test_a_read_by_a_different_account_returns_the_stored_provisional_results_and_makes_no_kitaru_call(self):
        loop_id = self.started()
        self.add_replay(0)
        self.assertEqual(self.provisional(loop_id), [FIRST])
        self.add_replay(1)
        mark = len(self.kitaru.requests)
        self.assertEqual(self.provisional(loop_id, TEAMMATE), [FIRST])
        # The identity check is the one call that a read by a different account makes.
        self.assertEqual([request.url.path for request in self.kitaru.requests[mark:]], [ME])

    def test_a_refresh_with_a_dashboard_session_reads_the_provisional_results(self):
        loop_id = self.started()
        self.add_replay(0)
        self.assertEqual(self.provisional(loop_id, SESSION), [FIRST])

    def test_stored_provisional_results_change_nothing_else_in_the_loop_status(self):
        loop_id = self.started()
        self.add_replay(0)
        self.add_replay(1)
        # A read by a different account moves nothing, so the two replies show what the read of the Loop owner stored.
        before = self.status(loop_id, TEAMMATE)
        self.assertEqual(self.provisional(loop_id), [FIRST, SECOND])
        after = self.status(loop_id, TEAMMATE)
        self.assertIsNone(before["experiments"][0]["runs"][0].pop("provisional"))
        self.assertEqual(after["experiments"][0]["runs"][0].pop("provisional"), [FIRST, SECOND])
        self.assertEqual(after, before)
        self.assertEqual((after["next"]["action"], after["spend"]["accounted_usd"]), ("collect", "0"))

    def test_the_run_evidence_route_gives_the_stored_provisional_results_of_an_open_run(self):
        loop_id = self.started()
        self.add_replay(0)
        self.assertEqual(self.provisional(loop_id), [FIRST])
        reply = self.api.get(f"{LOOPS}/{loop_id}/experiments/0/runs/1", headers=TEAMMATE)
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual((reply.json()["provisional"], reply.json()["result"], reply.json()["evidence"]),
                         ([FIRST], None, None))
