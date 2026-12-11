"""The Loop steps end to end: the v1 routes, the real KitaruLoopSteps, a fake Kitaru and a memory store.

Each test drives a Loop the way the Evalve MCP does: start it, poll its status, send a change, cancel.
Between calls the test plays the Kitaru workers by finishing runs in the fake.
"""

import copy
import json
import logging
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import boto3
import httpx
from botocore.exceptions import ReadTimeoutError
from botocore.stub import ANY, Stubber

from evalve_backend import loop_rules
from evalve_backend.executor import RunEvidence
from evalve_backend.loop_steps import StepUnavailable
from evalve_backend.loop_tasks import hash_secret
from evalve_backend.pricing import judge_cost
from evalve_backend.settings import FargateSettings
from evalve_backend.steps import _run_judge_cost
from fake_kitaru import AGENT_VERSION_ID, COHORT_VERSION_ID, CONTROL_MODEL, EVALUATOR_ID, FakeKitaru, fake_task_credential
from helpers import REFRESHED_JUDGE, TOKEN, client, refreshed_catalog
from memory_store import MemoryStore

LOOPS = "/evalve/v1/loops"
OWNER = {"Authorization": f"Bearer {TOKEN}"}
TEAMMATE = {"Authorization": "Bearer teammate-token"}
# The dashboard session of the Loop owner.
SESSION = {"Cookie": "evalve_session=session-token-value", "X-CSRF-Token": "csrf-token-value"}
ONLY_BEARER = {"detail": "Only a Bearer credential can start a Run. Use the Evalve MCP."}
ME = "/api/v1/accounts/me"
RUNS = r"/api/v1/experiments/[^/]+/runs"
START = {
    "name": "Support loop", "cohort_version_id": COHORT_VERSION_ID,
    "evaluators": [{"ref": "policy@1", "params": {"strict": True}}],
    "tool_policy": {"default": {"type": "history", "scope": "baseline", "on_miss": "fail"}}, "allowed_changes": ["system_prompt", "model"],
    "allowed_models": ["gpt-large"], "n": 2, "k": 2, "max_experiments": 6, "budget_usd": "2.00",
    "control_prompt": "Answer the customer.",
}
CHANGE = {"experiment": 1, "change": "Name the refund rule", "system_prompt": "Answer the customer. Cite the refund rule."}
# The settings of a deployment with the executor `fargate`.
FARGATE = {
    "executor": "fargate",
    "aws_region": "us-east-1",
    "agent_image_repository": "123456789012.dkr.ecr.us-east-1.amazonaws.com/agents",
    "fargate": FargateSettings(
        public_url="https://example.com/evalve", kitaru_public_url="https://example.com",
        cluster="evalve", subnet="subnet-1234", security_group="sg-1234",
        execution_role_arn="arn:aws:iam::123456789012:role/evalve-loop-task", log_group="/evalve/loop-task",
    ),
}


class StepsTest(unittest.TestCase):
    # Where the Runs of the Loops in the test execute.
    EXECUTOR = "kitaru"

    def setUp(self):
        self.kitaru = FakeKitaru(OWNER["Authorization"])
        self.kitaru.accounts[TEAMMATE["Authorization"]] = {"id": "account-2", "name": "teammate", "active": True}
        owner = self.kitaru.accounts[OWNER["Authorization"]]
        self.kitaru.dashboard_sessions[SESSION["Cookie"], SESSION["X-CSRF-Token"]] = owner
        self.store = MemoryStore()
        self.api = self.enterContext(client(self.kitaru, store=self.store, executor=self.EXECUTOR))

    # Calls of the Evalve MCP.

    def start(self, settings=None, *, key="start"):
        return self.api.post(LOOPS, headers=OWNER | {"Idempotency-Key": key}, json=START | (settings or {}))

    def started(self, *, key="start", **settings) -> str:
        reply = self.start(settings, key=key)
        self.assertEqual(reply.status_code, 201, reply.text)
        return reply.json()["loop_id"]

    def status(self, loop_id, headers=OWNER) -> dict:
        reply = self.api.get(f"{LOOPS}/{loop_id}", headers=headers)
        self.assertEqual(reply.status_code, 200, reply.text)
        return reply.json()

    def propose(self, loop_id, body=CHANGE):
        return self.api.post(f"{LOOPS}/{loop_id}/experiments", headers=OWNER, json=body)

    # The Kitaru workers.

    def latest_run(self) -> str:
        return list(self.kitaru.runs)[-1]

    def finish(self, outcome="pass", cost="0.04"):
        self.kitaru.finish(self.latest_run(), outcome, cost)

    def waiting_for_a_change(self, *, key="start", **settings) -> str:
        """Start a Loop with a target and play its n Control Runs, in each of which Case 1 fails. The mean
        of the Control Experiment is 0.5, under the target, so the Loop asks for the first change."""
        loop_id = self.started(key=key, **{"target": "0.9"} | settings)
        for _ in range(settings.get("n", START["n"])):
            self.finish("fail")
            self.status(loop_id)
        return loop_id

    def stored(self, loop_id) -> dict:
        return self.store.get_loop(None, loop_id)

    def outcomes(self, loop_id) -> list[list[str | None]]:
        return [[(run["result"] or {}).get("outcome") for run in experiment["runs"]]
                for experiment in self.stored(loop_id)["experiments"]]

    def end(self, loop_id) -> tuple:
        loop = self.stored(loop_id)
        return loop["status"], loop["outcome"]


class DriveAndRefreshTest(StepsTest):
    """Only a Bearer credential of the Loop owner drives a Loop. A dashboard session refreshes it."""

    def kitaru_calls_since(self, mark: int) -> set[str]:
        return {request.url.path for request in self.kitaru.requests[mark:]}

    def test_baseline_preview_suggests_minimal_selectors_without_starting_a_loop(self):
        def call(prompt, model, component):
            return {
                "node_type": "llm_call", "inputs": {"instructions": prompt}, "system_prompt_selector": "/instructions",
                "requested_model": model, "attributes": {"gen_ai.agent.name": component},
            }

        self.kitaru.session_nodes.update({
            "recorded-1": [call(" Prompt A ", "model-1", "tutor"), call("Prompt B", "model-1", "classifier")],
            "recorded-2": [call("Prompt A", "model-1", "tutor"), call("Prompt A", "model-2", "tutor")],
        })
        response = self.api.get(f"{LOOPS}/baseline-preview", headers=OWNER,
                                params={"cohort_version_id": COHORT_VERSION_ID})
        self.assertEqual(response.status_code, 200, response.text)
        detail = response.json()
        self.assertEqual(detail["sessions_with_pairs"], 2)
        self.assertEqual(detail["candidates"], [
            {"system_prompt": "Prompt A", "requested_model": "model-1", "components": ["tutor"],
             "selectors": {"control_prompt": "Prompt A", "control_model": "model-1"}},
            {"system_prompt": "Prompt A", "requested_model": "model-2", "components": ["tutor"],
             "selectors": {"control_model": "model-2"}},
            {"system_prompt": "Prompt B", "requested_model": "model-1", "components": ["classifier"],
             "selectors": {"control_prompt": "Prompt B"}},
        ])
        self.assertEqual(self.store.list_loops(None), [])
        self.assertTrue(all(request.method == "GET" for request in self.kitaru.requests))
        # With no `agent_version`, the preview does not need the name of the agent.
        self.assertEqual(self.kitaru.requests_to("GET", r"/api/v1/agents/[^/]+"), [])

    def test_baseline_preview_ignores_cohort_sessions_from_another_agent_version(self):
        recorded = self.kitaru.sessions["recorded-1"]
        recorded["agent_version_id"] = "older-version"
        version = self.kitaru.agent_versions[self.kitaru.sessions["recorded-2"]["agent_version_id"]]
        self.kitaru.session_nodes["recorded-2"] = [{
            "node_type": "llm_call", "inputs": {"instructions": "Prompt A"}, "system_prompt_selector": "/instructions",
            "requested_model": "model-1",
        }]
        response = self.api.get(f"{LOOPS}/baseline-preview", headers=OWNER, params={
            "cohort_version_id": COHORT_VERSION_ID, "agent_version": f"{version['agent_id']}@{version['version']}",
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["sessions_with_pairs"], 1)
        self.assertEqual(response.json()["candidates"][0]["selectors"], {})
        self.assertEqual(
            self.kitaru_calls_since(0) & {f"/api/v1/sessions/{session}/nodes" for session in self.kitaru.members},
            {"/api/v1/sessions/recorded-2/nodes"},
        )

    def test_control_baseline_comes_from_the_recorded_chat_call(self):
        body = {key: value for key, value in START.items() if key not in {"control_prompt", "control_model"}}
        reply = self.api.post(LOOPS, headers=OWNER | {"Idempotency-Key": "start"}, json=body | {"n": 1, "k": 1, "target": "0.9"})
        self.assertEqual(reply.status_code, 201, reply.text)
        loop_id = reply.json()["loop_id"]
        self.finish("fail")

        for replay in self.kitaru.replays.values():
            session_id = replay["result_session_id"]
            self.kitaru.session_nodes[session_id] = [
                {"id": f"{session_id}-embedding", "node_type": "llm_call",
                 "requested_model": "text-embedding-3-small", "inputs": {"text": "Refund question"}},
                {"id": f"{session_id}-chat", "node_type": "llm_call", "requested_model": "gpt-4o-mini",
                 "inputs": {"instructions": "  Answer using the refund policy.  "},
                 "system_prompt_selector": "/instructions"},
            ]

        detail = self.status(loop_id, SESSION)
        self.assertEqual(detail["next"]["action"], "needs_change")
        self.assertEqual(
            (detail["setup"]["control_prompt"], detail["setup"]["control_model"]),
            ("Answer using the refund policy.", "gpt-4o-mini"),
        )

    def test_concurrent_status_waits_for_control_baseline_to_be_saved(self):
        loop_id = self.started(control_prompt=None, n=1, k=1, target="0.9")
        self.finish("fail")
        reading_nodes, release_nodes = Event(), Event()

        def block_node_read():
            reading_nodes.set()
            self.assertTrue(release_nodes.wait(5))

        self.kitaru.observe("GET", r"/api/v1/sessions/[^/]+/nodes", block_node_read)
        with ThreadPoolExecutor(max_workers=1) as pool:
            settling = pool.submit(self.status, loop_id, SESSION)
            try:
                self.assertTrue(reading_nodes.wait(5))
                with client(self.kitaru, store=self.store) as reader:
                    response = reader.get(f"{LOOPS}/{loop_id}", headers=OWNER)
                self.assertEqual(response.status_code, 200, response.text)
                concurrent = response.json()
                self.assertEqual(concurrent["next"]["action"], "collect")
                self.assertIsNone(concurrent["setup"]["control_prompt"])
            finally:
                release_nodes.set()
            settled = settling.result(timeout=5)
        self.assertEqual(settled["next"]["action"], "needs_change")
        self.assertEqual(self.status(loop_id)["setup"], settled["setup"])

    def test_control_baseline_uses_replays_from_earlier_control_runs(self):
        loop_id = self.started(control_prompt=None, n=2, k=2, target="0.9")
        self.finish("pass")
        first_sessions = list(self.kitaru.session_nodes)
        self.assertEqual(self.status(loop_id)["next"]["action"], "collect")
        self.finish("fail")
        for session_id, nodes in self.kitaru.session_nodes.items():
            if session_id not in first_sessions:
                nodes.clear()
        detail = self.status(loop_id)
        self.assertEqual(detail["next"]["action"], "needs_change")
        self.assertEqual(detail["setup"]["control_prompt"], "Answer the customer.")

    def test_control_baseline_error_keeps_the_collected_run(self):
        loop_id = self.started(n=1, k=1, target="0.9")
        self.finish("fail")
        self.kitaru.session_nodes.clear()
        detail = self.status(loop_id)
        self.assertEqual((detail["status"], detail["outcome"], detail["next"]), ("failed", "error", None))
        self.assertIn("No Control Replay recorded a nonblank system prompt", detail["reason"])
        self.assertEqual(self.outcomes(loop_id), [["complete"]])

    def test_transient_control_node_failure_retries_collection(self):
        loop_id = self.started(n=1, k=1, target="0.9")
        self.finish("fail")
        self.kitaru.fail("GET", r"/api/v1/sessions/[^/]+/nodes", 503)
        response = self.api.get(f"{LOOPS}/{loop_id}", headers=OWNER)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.outcomes(loop_id), [[None]])
        self.assertEqual(self.status(loop_id)["next"]["action"], "needs_change")

    def test_the_kitaru_executor_returns_no_loop_task_status(self):
        reply = self.start()
        self.assertEqual(reply.status_code, 201, reply.text)
        self.assertIsNone(reply.json()["loop_task"])
        self.assertIsNone(self.status(reply.json()["loop_id"])["loop_task"])

    def test_a_dashboard_session_cannot_start_a_loop(self):
        reply = self.api.post(LOOPS, headers=SESSION | {"Idempotency-Key": "start"}, json=START)
        self.assertEqual((reply.status_code, reply.json()), (403, ONLY_BEARER))
        self.assertEqual(self.kitaru_calls_since(0), {ME})
        self.assertEqual(self.store.list_loops(None), [])

    def test_a_dashboard_session_cannot_propose_an_experiment(self):
        loop_id = self.waiting_for_a_change()
        before, mark = copy.deepcopy(self.stored(loop_id)), len(self.kitaru.requests)
        reply = self.api.post(f"{LOOPS}/{loop_id}/experiments", headers=SESSION, json=CHANGE)
        self.assertEqual((reply.status_code, reply.json()), (403, ONLY_BEARER))
        self.assertEqual(self.kitaru_calls_since(mark), {ME})
        self.assertEqual(self.stored(loop_id), before)
        # The same change with a Bearer credential starts Experiment 1, as before.
        self.assertEqual(self.propose(loop_id).status_code, 201)
        self.assertEqual(len(self.kitaru.runs), 3)

    def test_benchmark_status_collects_one_run_without_starting_another(self):
        self.api = self.enterContext(client(self.kitaru, store=self.store, app_settings={"allow_task_size_override": True}))
        loop_id = self.started(n=3)
        self.finish("pass")
        for headers in (TEAMMATE, SESSION):
            response = self.api.get(f"{LOOPS}/{loop_id}", params={"benchmark": "single_run"}, headers=headers)
            self.assertEqual(response.status_code, 403, response.text)
        observed = self.api.get(f"{LOOPS}/{loop_id}", params={"benchmark": "observe"}, headers=OWNER)
        self.assertIsNone(observed.json()["experiments"][0]["runs"][0]["result"])
        result = self.api.get(f"{LOOPS}/{loop_id}", params={"benchmark": "single_run"}, headers=OWNER)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["next"]["action"], "replay")
        self.assertEqual(self.outcomes(loop_id), [["complete"]])
        self.assertEqual(len(self.kitaru.requests_to("POST", RUNS)), 1)
        self.assertEqual(self.api.post(f"{LOOPS}/{loop_id}/cancel", headers=OWNER).status_code, 200)

    def test_benchmark_status_requires_the_operator_flag(self):
        loop_id = self.started()
        response = self.api.get(f"{LOOPS}/{loop_id}", params={"benchmark": "observe"}, headers=OWNER)
        self.assertEqual(response.status_code, 403)

    def test_a_refresh_records_a_finished_run_and_the_next_drive_starts_run_2(self):
        loop_id = self.started(n=3)
        self.finish("pass")
        detail = self.status(loop_id, SESSION)
        self.assertEqual((detail["status"], detail["next"]["action"]), ("running", "replay"))
        self.assertEqual(self.outcomes(loop_id), [["complete"]])
        self.assertEqual(len(self.kitaru.requests_to("POST", RUNS)), 1)
        # A second refresh has nothing to record, and it starts nothing.
        self.assertEqual(self.status(loop_id, SESSION)["next"]["action"], "replay")
        self.assertEqual(self.outcomes(loop_id), [["complete"]])
        self.assertEqual(len(self.kitaru.requests_to("POST", RUNS)), 1)
        # The Loop waits for a driving call.
        self.assertEqual(self.status(loop_id)["next"]["action"], "collect")
        self.assertEqual(self.outcomes(loop_id), [["complete", None]])
        self.assertEqual(len(self.kitaru.runs), 2)

    def test_a_refresh_of_a_run_that_is_not_finished_stores_only_its_provisional_results(self):
        loop_id = self.started()
        before = copy.deepcopy(self.stored(loop_id))
        self.assertEqual(self.status(loop_id, SESSION)["next"]["action"], "collect")
        # The refresh reads the Provisional results of the open Run (ADR 0014). No session is scored yet.
        before["experiments"][0]["runs"][0]["provisional"] = []
        self.assertEqual(self.stored(loop_id), before)

    def test_a_refresh_ends_a_loop_whose_last_result_makes_it_pass(self):
        loop_id = self.waiting_for_a_change()
        self.assertEqual(self.propose(loop_id).status_code, 201)
        for _ in range(3):
            self.finish("pass")
            self.status(loop_id)
        self.finish("pass")
        detail = self.status(loop_id, SESSION)
        self.assertEqual((detail["status"], detail["outcome"]), ("completed", "passed"))
        self.assertEqual(self.outcomes(loop_id), [["complete", "complete"], ["complete"] * 4])

    def test_a_refresh_does_not_send_a_start_that_never_reached_kitaru(self):
        self.kitaru.fail("POST", RUNS, 503)
        self.assertEqual(self.start().status_code, 503)
        (loop_id,) = self.store._loops
        self.assertEqual(self.status(loop_id, SESSION)["next"]["action"], "resume_start")
        self.assertEqual(len(self.kitaru.requests_to("POST", RUNS)), 1)
        self.assertEqual(self.kitaru.runs, {})
        self.status(loop_id)
        self.assertEqual(len(self.kitaru.runs), 1)

    def test_a_refresh_does_not_retry_an_incomplete_run(self):
        loop_id = self.started()
        self.finish("incomplete")
        for _ in range(2):
            self.assertEqual(self.status(loop_id, SESSION)["next"]["action"], "retry")
        self.assertEqual(self.outcomes(loop_id), [["incomplete"]])
        self.assertEqual(len(self.kitaru.requests_to("POST", RUNS)), 1)
        self.status(loop_id)
        self.assertEqual(self.outcomes(loop_id), [["incomplete", None]])

    def test_a_refresh_after_the_wait_limit_ends_the_loop_as_stopped_idle(self):
        loop_id = self.started(target="0.9")
        self.finish("fail")
        self.status(loop_id)
        self.finish("fail")
        self.assertEqual(self.status(loop_id, SESSION)["next"]["action"], "needs_change")
        self.store._loops[loop_id]["waiting_since"] -= timedelta(hours=25)
        detail = self.status(loop_id, SESSION)
        self.assertEqual((detail["status"], detail["outcome"]), ("cancelled", "stopped_idle"))

    def test_a_dashboard_session_cancels_a_loop_and_its_run(self):
        loop_id = self.started()
        reply = self.api.post(f"{LOOPS}/{loop_id}/cancel", headers=SESSION)
        self.assertEqual((reply.status_code, reply.json()["status"]), (200, "cancelled"))
        self.assertEqual(self.kitaru.runs[self.latest_run()]["status"], "canceled")

    def test_a_request_with_an_authorization_header_and_the_session_cookie_drives(self):
        loop_id = self.started(n=3)
        self.finish("pass")
        self.status(loop_id, OWNER | SESSION)
        self.assertEqual(self.outcomes(loop_id), [["complete", None]])


class PassingTest(StepsTest):
    def test_needs_change_samples_the_base_in_cohort_order_with_counts_from_its_first_runs(self):
        for number in range(8, 2, -1):
            self.kitaru.add_member(f"session-{number}")
        self.kitaru.add_member("uncounted-session")
        loop_id = self.started(n=5, k=1, target="0.9", budget_usd="12")
        for run in range(1, 6):
            results = {(index, "policy"): [run not in (2, 4)] for index in range(8)}
            results[8, "policy"] = [None if run == 5 else False]
            self.kitaru.finish(self.latest_run(), results=results)
            self.status(loop_id)
        self.assertEqual(self.propose(loop_id).status_code, 201)
        for _ in range(5):
            self.kitaru.finish(self.latest_run(), results={(index, "policy"): [False] for index in range(8)})
            self.status(loop_id)

        needs = self.status(loop_id)["needs"]
        self.assertEqual((needs["experiment"], needs["base_experiment"], needs["mean"]), (2, 0, "0.6000"))
        self.assertEqual([session["session_id"] for session in needs["sessions"]], self.kitaru.members)
        self.assertEqual([session["group"] for session in needs["sessions"]], ["inconsistent"] * 8 + [None])
        failed, passing = needs["failed_cases"], needs["passing_cases"]
        self.assertEqual([case["baseline_session_id"] for case in failed], self.kitaru.members[:6])
        self.assertEqual([(case["run_number"], case["failed_runs"], case["scored_runs"]) for case in failed],
                         [(2, 2, 5)] * 6)
        self.assertEqual([case["baseline_session_id"] for case in passing], self.kitaru.members[:3])
        self.assertEqual([case["run_number"] for case in passing], [1, 1, 1])

        latest = needs["latest_run"]
        self.assertEqual((latest["experiment_number"], latest["run_number"]), (1, 5))
        self.assertEqual(len(latest["sessions"]), 9)
        self.assertEqual(latest["evidence_page"], {"total": 8, "remaining": 2, "next_offset": 6})
        self.assertEqual([case["baseline_session_id"] for case in latest["failed_cases"]], self.kitaru.members[:6])
        self.assertEqual([base["experiment_number"] for base in needs["eligible_bases"]], [0, 1])
        self.assertEqual(needs["eligible_bases"][0]["system_prompt"], needs["system_prompt"])
        page = self.api.get(f"{LOOPS}/{loop_id}/experiments/1/runs/5", headers=OWNER,
                            params={"replays": "failed", "offset": latest["evidence_page"]["next_offset"]}).json()
        self.assertEqual(page["evidence_page"], {"total": 8, "remaining": 0, "next_offset": None})
        self.assertEqual([case["baseline_session_id"] for case in page["evidence"]], self.kitaru.members[6:8])

    def test_run_evidence_counts_failures_beyond_the_first_page_of_replays(self):
        for number in range(3, 10):
            self.kitaru.add_member(f"recorded-{number}")
        loop_id = self.started(n=1, k=1, target="1")
        self.kitaru.finish(self.latest_run(), results={(7, "policy"): [False], (8, "policy"): [False]})
        self.status(loop_id)
        path = f"{LOOPS}/{loop_id}/experiments/0/runs/1"
        all_replays = self.api.get(path, headers=OWNER, params={"offset": 0}).json()
        self.assertEqual(all_replays["failed_count"], 2)
        self.assertEqual(all_replays["failed_cases"], [])
        failed = self.api.get(path, headers=OWNER, params={"offset": 0, "replays": "failed"}).json()
        self.assertEqual(failed["failed_count"], 2)
        self.assertEqual([row["baseline_session_id"] for row in failed["evidence"]], self.kitaru.members[7:])
        self.assertEqual(failed["failed_cases"], [])
        first = self.api.get(path, headers=OWNER, params={"replays": "failed", "page_size": 1}).json()
        self.assertEqual(first["evidence_page"], {"total": 2, "remaining": 1, "next_offset": 8})
        last = self.api.get(path, headers=OWNER, params={"replays": "failed", "offset": 8}).json()
        self.assertEqual([row["baseline_session_id"] for row in last["evidence"]], self.kitaru.members[8:])

    def test_compact_status_keeps_one_copy_of_the_exact_prompt(self):
        prompt = "an exact Control prompt"
        loop_id = self.started(n=1, k=1, target="1", control_prompt=prompt, allowed_models=["gpt-4.1"])
        self.finish("fail")
        for nodes in self.kitaru.session_nodes.values():
            nodes[0]["inputs"]["instructions"] = prompt
        self.status(loop_id)
        response = self.propose(loop_id, {"experiment": 1, "change": "Compare models.", "model": "gpt-4.1",
                                         "estimate_usd": "0.15"})
        self.assertEqual(response.status_code, 201, response.text)
        self.finish("fail")
        normal = self.status(loop_id)
        compact = self.api.get(f"{LOOPS}/{loop_id}", headers=OWNER, params={"compact": True}).json()
        self.assertEqual(normal["setup"]["control_prompt"], prompt)
        self.assertIsNone(compact["setup"].get("control_prompt"))
        self.assertEqual(compact["needs"]["system_prompt"], prompt)
        self.assertEqual(json.dumps(compact).count(prompt), 1)
        control, candidate = compact["needs"]["eligible_bases"]
        self.assertEqual(candidate["model"], "gpt-4.1")
        for base in (control, candidate):
            self.assertTrue(base["system_prompt_omitted"])
            self.assertEqual(base["system_prompt_from_experiment"], compact["needs"]["base_experiment"])

    def test_compact_terminal_status_omits_previous_prompts_but_preserves_a_draft_prs_inputs(self):
        self.kitaru.agent_versions[AGENT_VERSION_ID]["run_spec"]["env"]["EVALVE_COMMIT"] = "a" * 40
        for successful in (False, True):
            with self.subTest(successful=successful):
                loop_id = self.waiting_for_a_change(key=f"compact-{successful}", n=1, k=1, max_experiments=2,
                                                   draft_pr=successful)
                tried_prompt = "Tried prompt. " * 3000
                winning_prompt = "Winning prompt. " * 3000
                self.assertEqual(self.propose(loop_id, CHANGE | {"system_prompt": tried_prompt}).status_code, 201)
                self.finish("fail")
                self.status(loop_id)
                response = self.propose(loop_id, CHANGE | {"experiment": 2, "system_prompt": winning_prompt})
                self.assertEqual(response.status_code, 201, response.text)
                for _ in range(2 if successful else 1):
                    self.finish("pass" if successful else "fail")
                    self.status(loop_id)
                path = f"{LOOPS}/{loop_id}"
                compact = self.api.get(path, headers=OWNER, params={"compact": True})
                self.assertEqual(compact.status_code, 200, compact.text[:400])
                detail = compact.json()
                self.assertEqual(detail["outcome"], "passed" if successful else "max_experiments")
                self.assertNotIn(tried_prompt, compact.text)
                self.assertEqual(compact.text.count(winning_prompt), int(successful))
                self.assertEqual(detail["setup"]["control_prompt"], START["control_prompt"] if successful else None)
                self.assertTrue(detail["experiments"][1]["proposed_system_prompt_omitted"])
                self.assertEqual(detail["experiments"][1]["proposed_edit"], {})
                self.assertEqual(self.api.get(f"{path}/experiments/1/prompt", headers=OWNER).json()["system_prompt"],
                                 tried_prompt)

    def test_oversized_prompts_and_failures_remain_available_by_explicit_request(self):
        prompt = "é" * 13_000
        reply = 'é🙂"\n' * 9_000
        loop_id = self.started(n=1, k=1, target="1", control_prompt=prompt)
        self.kitaru.finish(self.latest_run(), results={(0, "policy"): [False], (1, "policy"): [False]})
        first_replay = next(iter(self.kitaru.replays.values()))
        self.kitaru.sessions[first_replay["result_session_id"]]["outputs"] = reply
        for nodes in self.kitaru.session_nodes.values():
            nodes[0]["inputs"]["instructions"] = prompt
        path = f"{LOOPS}/{loop_id}"
        detail = self.api.get(path, headers=OWNER, params={"compact": True}).json()
        needs = detail["needs"]
        self.assertTrue(needs["system_prompt_omitted"])
        self.assertIsNone(needs["system_prompt"])
        self.assertIsNone(needs["eligible_bases"][0]["system_prompt_from_experiment"])
        page = needs["latest_run"]
        self.assertEqual(len(page["sessions"]), 2)
        self.assertEqual(page["failed_cases"], [])
        self.assertEqual(page["evidence_page"], {"total": 2, "remaining": 2, "next_offset": 0})
        base = self.api.get(f"{path}/experiments/0/prompt", headers=OWNER).json()
        self.assertEqual(base["system_prompt"], prompt)

        run_path = f"{path}/experiments/0/runs/1"
        evidence = self.api.get(run_path, headers=OWNER, params={"replays": "failed", "offset": 0}).json()
        self.assertEqual(evidence["oversized_replay_id"], first_replay["id"])
        self.assertEqual(evidence["evidence"], [])
        self.assertEqual(evidence["evidence_page"], {"total": 2, "remaining": 1, "next_offset": 1})
        next_page = self.api.get(run_path, headers=OWNER,
                                 params={"replays": "failed", "offset": evidence["evidence_page"]["next_offset"]}).json()
        self.assertEqual([row["reply"] for row in next_page["evidence"]], ["reply 1"])
        self.assertIsNone(next_page["evidence_page"]["next_offset"])

        chunk_path = f"{run_path}/replays/{first_replay['id']}/chunk"
        read_run = self.enterContext(patch.object(self.store, "get_run", wraps=self.store.get_run))
        chunks, offset, revision = [], 0, None
        while offset is not None:
            query = {"offset": offset, "revision": revision} if revision is not None else {"offset": offset}
            chunk = self.api.get(chunk_path, headers=OWNER, params=query)
            self.assertEqual(chunk.status_code, 200, chunk.text[:400])
            self.assertLess(len(chunk.content), 24_000)
            data = chunk.json()
            chunks.append(data["text"])
            revision = data["revision"]
            if data["next_offset"] is not None:
                self.assertEqual(data["next_offset"], offset + len(data["text"]))
            offset = data["next_offset"]
        read_run.assert_called_once_with(None, loop_id, 0, 1)
        original = self.api.get(run_path, headers=OWNER).json()["evidence"][0]
        self.assertEqual(original["reply"], reply)
        self.assertEqual(json.loads("".join(chunks)), original)
        stale = self.api.get(chunk_path, headers=OWNER, params={"offset": 4000, "revision": "0" * 64})
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(self.api.get(f"{run_path}/replays/missing/chunk", headers=OWNER).status_code, 404)

    def test_evidence_pages_respect_the_byte_budget_and_requested_row_count(self):
        for number in range(3, 7):
            self.kitaru.add_member(f"session-{number}")
        loop_id = self.started(n=1, k=1, target="1")
        self.kitaru.finish(self.latest_run(), results={(i, "policy"): [False] for i in range(6)})
        for session in self.kitaru.sessions.values():
            session["outputs"] = "x" * 7_000
        self.status(loop_id)
        path = f"{LOOPS}/{loop_id}/experiments/0/runs/1"
        for replays in ("failed", "all"):
            page = self.api.get(path, headers=OWNER, params={"replays": replays, "offset": 0}).json()
            self.assertEqual(len(page["evidence"]), 3)
            self.assertEqual(page["failed_cases"], [])
            self.assertEqual(page["evidence_page"], {"total": 6, "remaining": 3, "next_offset": 3})
        small = self.api.get(path, headers=OWNER, params={"replays": "failed", "page_size": 1}).json()
        self.assertEqual(len(small["evidence"]), 1)
        self.assertEqual(small["evidence_page"]["next_offset"], 1)

    def test_all_replay_pages_keep_a_large_failure_whole_when_it_fits_once(self):
        loop_id = self.started(n=1, k=1, target="1")
        self.finish("fail")
        first = next(iter(self.kitaru.replays.values()))
        reply = "x" * 15_000
        self.kitaru.sessions[first["result_session_id"]]["outputs"] = reply
        self.status(loop_id)
        path = f"{LOOPS}/{loop_id}/experiments/0/runs/1"
        page = self.api.get(path, headers=OWNER, params={"replays": "all", "offset": 0}).json()
        self.assertIsNone(page["oversized_replay_id"])
        self.assertEqual(page["evidence"][0]["reply"], reply)
        self.assertEqual(page["failed_cases"], [])
        unpaged = self.api.get(path, headers=OWNER).json()
        self.assertEqual(unpaged["failed_cases"], [unpaged["evidence"][0]])

    def test_a_later_passing_run_does_not_hide_the_previous_failure(self):
        loop_id = self.started(n=2, k=2, target="1")
        self.finish("fail")
        self.status(loop_id)
        self.finish("pass")
        needs = self.status(loop_id)["needs"]
        latest = needs["latest_run"]
        self.assertEqual((latest["experiment_number"], latest["run_number"]), (0, 1))
        self.assertEqual([session["result"] for session in latest["sessions"]], ["fail", "pass"])
        self.assertEqual([row["reply"] for row in latest["failed_cases"]], ["reply 0"])

    def test_status_caps_each_preview_and_run_evidence_returns_the_original_values(self):
        loop_id = self.started(n=1, k=1, target="0.9")
        run_id = self.latest_run()
        self.finish("fail")
        failed, passing = [row for row in self.kitaru.replays.values() if row["experiment_run_id"] == run_id]
        replay_input = {"messages": [{"role": "user", "content": "é" * 3000}], "metadata": [True, None]}
        reply = "r" * 3000
        explanation = "e" * 3000
        failed_session = failed["result_session_id"]
        self.kitaru.sessions[failed_session].update(inputs=replay_input, outputs=reply)
        self.kitaru.sessions[passing["result_session_id"]].update(inputs="Short input", outputs={"text": reply})
        for evaluation in self.kitaru.evaluations.values():
            if evaluation["session_id"] == failed_session:
                evaluation["explanation"] = explanation

        needs = self.status(loop_id)["needs"]
        [sample] = needs["failed_cases"]
        self.assertEqual(sample["input"], json.dumps(replay_input, ensure_ascii=False)[:1200])
        self.assertEqual(sample["reply"], reply[:1200])
        self.assertEqual((sample["input_truncated"], sample["reply_truncated"]), (True, True))
        preview = sample["evaluations"]["policy@1"]
        self.assertEqual((preview["explanation"], preview["explanation_truncated"]), (explanation[:1200], True))
        [passed] = needs["passing_cases"]
        self.assertEqual(passed["input"], "Short input")
        self.assertEqual(passed["reply"], json.dumps({"text": reply})[:1200])
        self.assertEqual((passed["input_truncated"], passed["reply_truncated"]), (False, True))
        self.assertFalse(passed["evaluations"]["policy@1"]["explanation_truncated"])

        path = f"{LOOPS}/{loop_id}/experiments/{needs['base_experiment']}/runs/{sample['run_number']}"
        response = self.api.get(path, headers=OWNER)
        self.assertEqual(response.status_code, 200, response.text)
        row = next(row for row in response.json()["evidence"] if row["replay_id"] == sample["replay_id"])
        self.assertEqual(row["input"], replay_input)
        self.assertEqual(row["reply"], reply)
        self.assertEqual(row["evaluations"]["policy@1"]["explanation"], explanation)
        [original] = needs["latest_run"]["failed_cases"]
        self.assertEqual(original, row)

    def test_a_control_experiment_in_which_each_session_passes_each_run_is_already_passing(self):
        loop_id = self.started()
        self.finish("pass")
        self.assertEqual(self.status(loop_id)["next"]["action"], "collect")
        self.assertEqual(len(self.kitaru.runs), 2)
        self.finish("pass")
        detail = self.status(loop_id)
        self.assertEqual((detail["status"], detail["outcome"]), ("completed", "already_passing"))
        self.assertEqual(self.outcomes(loop_id), [["complete", "complete"]])

    def test_a_session_that_fails_in_run_1_does_not_end_the_control_experiment(self):
        loop_id = self.started(target="0.9")
        self.finish("fail")
        self.assertEqual(self.status(loop_id)["next"]["action"], "collect")
        self.assertEqual(len(self.kitaru.runs), 2)

    def test_a_control_experiment_below_the_target_asks_for_a_change(self):
        loop_id = self.waiting_for_a_change()
        detail = self.status(loop_id)
        self.assertEqual((detail["next"]["action"], detail["next"]["experiment"]), ("needs_change", 1))
        self.assertNotIn("green_streak", detail["next"])
        self.assertEqual([case["case"] for case in detail["needs"]["failed_cases"]], ["Case 1"])
        # The agent reads what it answered before it proposes a change.
        self.assertEqual([case["reply"] for case in detail["needs"]["failed_cases"]], ["reply 0"])
        self.assertIsNotNone(self.stored(loop_id)["waiting_since"])
        self.assertEqual(len(self.kitaru.runs), 2)

    def test_a_change_starts_experiment_1_and_an_experiment_1_that_reaches_the_target_passes(self):
        loop_id = self.waiting_for_a_change()
        baseline_model = self.status(loop_id)["setup"]["control_model"]
        reply = self.propose(loop_id)
        self.assertEqual(reply.status_code, 201, reply.text)
        experiment = self.kitaru.experiments[reply.json()["experiment_id"]]
        self.assertEqual(experiment["name"], f"evalve-{loop_id}-exp-1")
        self.assertEqual(experiment["override"]["system_prompt"], CHANGE["system_prompt"])
        self.assertEqual(experiment["override"]["model"], baseline_model)
        self.assertEqual(self.stored(loop_id)["experiments"][1]["override"], {
            "system_prompt": CHANGE["system_prompt"], "model": baseline_model,
        })
        self.assertIsNone(self.stored(loop_id)["waiting_since"])
        for _ in range(3):
            self.finish("pass")
            self.status(loop_id)
        self.finish("pass")
        detail = self.status(loop_id)
        self.assertEqual((detail["status"], detail["outcome"]), ("completed", "passed"))
        self.assertEqual(detail["winner"]["experiment"], 1)
        self.assertEqual(self.outcomes(loop_id), [["complete", "complete"], ["complete"] * 4])
        self.assertEqual((detail["setup"]["control_prompt"], detail["setup"]["control_model"]),
                         (START["control_prompt"], baseline_model))

    def test_an_experiment_at_the_target_runs_its_confirmation_runs_and_the_winner_has_two_means(self):
        loop_id = self.waiting_for_a_change()
        self.assertEqual(self.propose(loop_id).status_code, 201)
        for _ in range(2):
            self.finish("pass")
            self.status(loop_id)
        detail = self.status(loop_id)
        experiment = detail["experiments"][1]
        self.assertEqual((detail["status"], experiment["state"]), ("running", "confirming"))
        self.assertEqual((experiment["mean"], experiment["confirmation_mean"]), ("1.0000", None))
        self.assertEqual(len(self.kitaru.runs), 5)
        for _ in range(2):
            self.finish("pass")
            self.status(loop_id)
        detail = self.status(loop_id)
        self.assertEqual((detail["status"], detail["outcome"]), ("completed", "passed"))
        self.assertEqual((detail["experiments"][1]["state"], detail["experiments"][1]["confirmation_mean"]),
                         ("passed", "1.0000"))
        report = self.api.get(f"{LOOPS}/{loop_id}/report", headers=OWNER).json()
        self.assertEqual((report["winner"]["mean"], report["winner"]["confirmation_mean"]), ("1.0000", "1.0000"))

    def test_an_experiment_that_misses_the_target_on_its_confirmation_runs_does_not_pass(self):
        loop_id = self.waiting_for_a_change()
        prompt = CHANGE["system_prompt"] + " Keep it concise." * 200
        self.assertEqual(self.propose(loop_id, CHANGE | {"system_prompt": prompt}).status_code, 201)
        for outcome in ("pass", "pass", "pass", "fail"):
            self.finish(outcome)
            self.status(loop_id)
        detail = self.status(loop_id)
        self.assertEqual((detail["status"], detail["next"]["action"]), ("running", "needs_change"))
        self.assertEqual((detail["experiments"][1]["state"], detail["experiments"][1]["mean"],
                          detail["experiments"][1]["confirmation_mean"]), ("not_passed", "1.0000", "0.5000"))
        self.assertIsNone(detail["winner"])
        needs = detail["needs"]
        self.assertEqual((needs["experiment"], needs["base_experiment"], needs["mean"]), (2, 1, "1.0000"))
        self.assertEqual((needs["system_prompt"], needs["model"]), (prompt, CONTROL_MODEL))
        self.assertEqual(needs["overrides_tried"], [{"system_prompt": prompt[:1200]}])
        compact = self.api.get(f"{LOOPS}/{loop_id}", headers=OWNER, params={"compact": True}).json()
        self.assertEqual(compact["needs"]["overrides_tried"], [{"system_prompt_omitted": True}])
        self.assertEqual(self.stored(loop_id)["experiments"][1]["proposed_edit"], {"system_prompt": prompt})
        self.assertEqual([session["group"] for session in needs["sessions"]], ["consistent_pass", "consistent_pass"])
        self.assertEqual(needs["failed_cases"], [])
        self.assertEqual([case["run_number"] for case in needs["passing_cases"]], [1, 1])

    def test_proposer_can_choose_control_and_record_why_even_when_a_candidate_scored_higher(self):
        loop_id = self.waiting_for_a_change(n=1, k=1, allowed_changes=["model", "system_prompt"],
                                            allowed_models=["gpt-4.1"])
        first = self.propose(loop_id, CHANGE | {"base_experiment": 0, "base_rationale": "Start from Control."})
        self.assertEqual(first.status_code, 201, first.text)
        for outcome in ("pass", "fail"):
            self.finish(outcome)
            self.status(loop_id)
        needs = self.status(loop_id)["needs"]
        self.assertEqual(needs["base_experiment"], 1)
        retry = self.propose(loop_id)
        self.assertEqual(retry.status_code, 201, retry.text)
        self.assertEqual(retry.json()["experiment_id"], first.json()["experiment_id"])
        self.assertEqual([base["experiment_number"] for base in needs["eligible_bases"]], [0, 1])
        body = {"experiment": 2, "change": "Try a different model", "model": "gpt-4.1", "estimate_usd": "0.15", "base_experiment": 0,
                "base_rationale": "Keep the original prompt for the model comparison."}
        reply = self.propose(loop_id, body)
        self.assertEqual(reply.status_code, 201, reply.text)
        self.assertEqual(reply.json()["base_rationale"], body["base_rationale"])
        stored = self.status(loop_id)["experiments"][2]
        self.assertEqual(stored["base_experiment"], 0)
        self.assertEqual(stored["base_rationale"], body["base_rationale"])
        self.assertEqual(stored["override"]["system_prompt"], needs["eligible_bases"][0]["system_prompt"])
        self.assertEqual(self.propose(loop_id, body).json(), reply.json())
        retried = self.propose(loop_id, body | {"base_rationale": "Use the Control prompt for comparison."})
        self.assertEqual(retried.status_code, 201, retried.text)
        self.assertEqual(retried.json()["experiment_id"], reply.json()["experiment_id"])
        self.assertEqual(retried.json()["base_rationale"], body["base_rationale"])
        self.assertEqual(retried.json()["notice"]["differing_fields"], ["base_rationale"])
        self.assertEqual(self.propose(loop_id, body | {"base_experiment": 1}).status_code, 409)
        implicit = {key: value for key, value in body.items() if key not in ("base_experiment", "base_rationale")}
        self.assertEqual(self.propose(loop_id, implicit).status_code, 409)

    def test_retry_can_name_the_original_default_base_without_rewriting_its_rationale(self):
        loop_id = self.waiting_for_a_change(n=1, k=1)
        original = self.propose(loop_id)
        self.assertEqual(original.status_code, 201, original.text)
        request = CHANGE | {"base_experiment": 0, "base_rationale": "It is the recorded Control prompt."}
        retried = self.propose(loop_id, request)
        self.assertEqual(retried.status_code, 201, retried.text)
        self.assertEqual(retried.json()["experiment_id"], original.json()["experiment_id"])
        self.assertIsNone(retried.json()["base_rationale"])
        self.assertEqual(retried.json()["notice"]["differing_fields"], ["base_rationale"])
        self.assertIsNone(self.status(loop_id)["experiments"][1]["base_rationale"])
        self.assertEqual(self.propose(loop_id, request | {"base_experiment": 1}).status_code, 409)

    def test_proposer_cannot_select_an_incomplete_experiment_or_omit_the_rationale(self):
        loop_id = self.waiting_for_a_change(n=1, k=1)
        self.assertEqual(self.propose(loop_id).status_code, 201)
        for _ in range(2):
            self.finish("incomplete")
            self.status(loop_id)
        body = CHANGE | {"experiment": 2, "system_prompt": "A second prompt."}
        no_reason = self.propose(loop_id, body | {"base_experiment": 0})
        self.assertEqual(no_reason.status_code, 422)
        incomplete = self.propose(loop_id, body | {"base_experiment": 1, "base_rationale": "It had one useful edit."})
        self.assertEqual(incomplete.status_code, 422)
        self.assertEqual(incomplete.json()["detail"], "Choose an earlier Experiment with all of its qualification Runs scored.")
        self.assertEqual(len(self.status(loop_id)["experiments"]), 2)

    def test_a_model_outside_the_start_list_is_refused_before_a_run_starts(self):
        allowed_models = ["provider/zeta:2026-12-01", "provider/Alpha-v2"]
        loop_id = self.waiting_for_a_change(n=1, k=1, allowed_changes=["model"], allowed_models=allowed_models)
        self.assertEqual(self.status(loop_id)["setup"]["allowed_models"], allowed_models)
        mark = len(self.kitaru.requests)

        reply = self.propose(loop_id, {
            "experiment": 1, "change": "Try a different model", "model": "provider/alpha-v2", "estimate_usd": "0.20",
        })

        self.assertEqual(reply.status_code, 422, reply.text)
        self.assertEqual(reply.json()["detail"], "The candidate model must be selected in the form.")
        self.assertEqual([request.url.path for request in self.kitaru.requests[mark:]], [ME])
        self.assertEqual(self.outcomes(loop_id), [["complete"]])

    def test_model_candidate_uses_the_recorded_prompt_and_requires_an_estimate_for_the_new_model(self):
        loop_id = self.started(control_prompt=None, n=1, k=1, target="0.9")
        self.finish("fail")
        for nodes in self.kitaru.session_nodes.values():
            nodes[0]["inputs"]["instructions"] = "Recorded prompt."
        self.status(loop_id)

        same_prompt = self.propose(loop_id, CHANGE | {"system_prompt": "  Recorded prompt.  "})
        self.assertEqual(same_prompt.status_code, 422, same_prompt.text)
        model_change = {"experiment": 1, "change": "Try a larger model", "model": "gpt-large"}
        missing_estimate = self.propose(loop_id, model_change)
        self.assertEqual(missing_estimate.status_code, 422, missing_estimate.text)
        self.assertIn("Provide an estimate", missing_estimate.json()["detail"])
        reply = self.propose(loop_id, model_change | {"estimate_usd": "0.20"})
        self.assertEqual(reply.status_code, 201, reply.text)
        experiment = self.kitaru.experiments[reply.json()["experiment_id"]]
        self.assertEqual(experiment["override"]["system_prompt"], "Recorded prompt.")
        self.assertEqual(experiment["override"]["model"], "gpt-large")
        self.assertEqual(self.stored(loop_id)["experiments"][1]["override"], {
            "system_prompt": "Recorded prompt.", "model": "gpt-large",
        })

    def test_an_incomplete_run_is_retried_and_does_not_count_toward_the_n_runs(self):
        loop_id = self.started()
        for outcome in ("pass", "incomplete", "pass"):
            self.finish(outcome)
            detail = self.status(loop_id)
        self.assertEqual((detail["status"], detail["outcome"]), ("completed", "already_passing"))
        self.assertEqual(self.outcomes(loop_id), [["complete", "incomplete", "complete"]])


TWO_EVALUATORS = {"evaluators": [{"ref": "policy@1", "params": {"strict": True}}, {"ref": "tone@1"}]}
TONE_APPLIES_TO_NO_SESSION = {
    "evaluator": "tone@1",
    "reason": "It applies to no session of the cohort. In the Runs of the Control Experiment, "
              "it gave an N/A for each session.",
}


class WhereAnEvaluatorAppliesTest(StepsTest):
    """A Loop with two evaluators, `policy@1` and `tone@1`, on the two sessions `Case 1` and `Case 2`."""

    def finish_with(self, **results):
        """Finish the latest run. `tone_2=[None]` is what `tone` writes for `Case 2`: one verdict (or None,
        for a result with no verdict) for each result. An empty list is no result. Each other result passes."""
        written = {(int(key[-1]) - 1, key[:-2]): value for key, value in results.items()}
        self.kitaru.finish(self.latest_run(), "pass", results=written)

    def evidence(self, loop_id, experiment, run) -> list[dict]:
        reply = self.api.get(f"{LOOPS}/{loop_id}/experiments/{experiment}/runs/{run}", headers=OWNER)
        self.assertEqual(reply.status_code, 200, reply.text)
        return reply.json()["evidence"]

    def control_with(self, **results) -> str:
        """Start a Loop with a target and play its two Control Runs, each with these results."""
        loop_id = self.started(**TWO_EVALUATORS, target="0.9")
        for _ in range(2):
            self.finish_with(**results)
            self.status(loop_id)
        return loop_id

    def waiting_for_experiment_1(self, **control_results) -> str:
        loop_id = self.control_with(**control_results)
        self.assertEqual(self.status(loop_id)["next"]["action"], "needs_change")
        reply = self.propose(loop_id)
        self.assertEqual(reply.status_code, 201, reply.text)
        return loop_id

    def test_a_session_with_an_n_a_from_one_evaluator_still_counts_through_the_other(self):
        loop_id = self.control_with(policy_1=[False], tone_1=[None])
        detail = self.status(loop_id)
        self.assertEqual([case["case"] for case in detail["needs"]["failed_cases"]], ["Case 1"])
        evaluations = detail["needs"]["failed_cases"][0]["evaluations"]
        self.assertEqual((evaluations["tone@1"]["n_a"], evaluations["tone@1"]["counts"]), (True, False))
        self.assertEqual((evaluations["policy@1"]["passed"], evaluations["policy@1"]["counts"]), (False, True))

    def test_an_n_a_in_the_control_experiment_stops_that_result_from_counting_in_each_later_run(self):
        loop_id = self.waiting_for_experiment_1(policy_1=[False], tone_1=[None])
        # Runs 3 and 4 are the confirmation Runs.
        for run in (1, 2, 3, 4):
            self.finish_with(tone_1=[False])
            self.status(loop_id)
            case_1 = self.evidence(loop_id, 1, run)[0]
            self.assertEqual((case_1["case"], case_1["passed"], case_1["counts"]), ("Case 1", True, True))
            self.assertEqual((case_1["evaluations"]["tone@1"]["passed"], case_1["evaluations"]["tone@1"]["counts"]),
                             (False, False))
        self.assertEqual(self.end(loop_id), ("completed", "passed"))

    def test_after_the_control_experiment_an_n_a_from_an_evaluator_that_applies_is_a_fail(self):
        loop_id = self.waiting_for_experiment_1(policy_1=[False])
        self.finish_with(tone_2=[None])
        self.status(loop_id)
        self.finish_with(tone_2=[None])
        detail = self.status(loop_id)
        self.assertEqual((detail["next"]["action"], detail["next"]["experiment"]), ("needs_change", 2))
        self.assertEqual(detail["needs"]["base_experiment"], 0)
        [case] = self.evidence(loop_id, 1, 1)[1:]
        tone = case["evaluations"]["tone@1"]
        self.assertEqual((case["case"], tone["passed"], tone["n_a"], tone["counts"]), ("Case 2", None, True, True))

    def test_a_later_n_a_in_the_control_experiment_also_changes_the_totals_and_failed_cases_of_an_earlier_run(self):
        loop_id = self.started(**TWO_EVALUATORS, target="0.9")
        self.finish_with(tone_1=[False])
        self.status(loop_id)
        self.finish_with(tone_1=[None])
        result = self.status(loop_id)["experiments"][0]["runs"][0]["result"]
        self.assertEqual((result["passed"], result["failed"]), (2, 0))
        self.assertEqual([session["result"] for session in result["sessions"]], ["pass", "pass"])
        reply = self.api.get(f"{LOOPS}/{loop_id}/experiments/0/runs/1", headers=OWNER).json()
        self.assertEqual(((reply["result"]["passed"], reply["result"]["failed"]), reply["failed_cases"]), ((2, 0), []))
        case_1 = reply["evidence"][0]
        self.assertEqual((case_1["passed"], case_1["evaluations"]["tone@1"]["counts"]), (True, False))

    def test_a_failure_page_continues_after_a_later_control_run_removes_an_earlier_failure(self):
        loop_id = self.started(**TWO_EVALUATORS, target="0.9")
        self.finish_with(tone_1=[False], policy_2=[False])
        self.status(loop_id)
        path = f"{LOOPS}/{loop_id}/experiments/0/runs/1"
        query = {"page_size": 1, "replays": "failed"}
        first = self.api.get(path, headers=OWNER, params=query).json()
        self.assertEqual([row["case"] for row in first["evidence"]], ["Case 1"])
        self.assertEqual(first["evidence_page"], {"total": 2, "remaining": 1, "next_offset": 1})
        self.finish_with(tone_1=[None])
        self.status(loop_id)
        second = self.api.get(path, headers=OWNER, params=query | {"offset": first["evidence_page"]["next_offset"]}).json()
        self.assertEqual([row["case"] for row in second["evidence"]], ["Case 2"])
        self.assertEqual(second["evidence_page"], {"total": 1, "remaining": 0, "next_offset": None})

    def test_replay_chunk_continuations_detect_a_changed_control_verdict(self):
        loop_id = self.started(**TWO_EVALUATORS, target="0.9")
        self.finish_with(tone_1=[False])
        replay = next(iter(self.kitaru.replays.values()))
        self.kitaru.sessions[replay["result_session_id"]]["outputs"] = "x" * 9000
        self.status(loop_id)
        path = f"{LOOPS}/{loop_id}/experiments/0/runs/1/replays/{replay['id']}/chunk"
        first = self.api.get(path, headers=OWNER).json()
        self.finish_with(tone_1=[None])
        self.status(loop_id)
        continuation = self.api.get(path, headers=OWNER, params={
            "offset": first["next_offset"], "revision": first["revision"],
        })
        self.assertEqual(continuation.status_code, 409)
        fresh = self.api.get(path, headers=OWNER).json()
        self.assertNotEqual(fresh["revision"], first["revision"])

    def test_needs_change_uses_finalized_control_applicability_to_pick_the_first_failure(self):
        loop_id = self.started(**TWO_EVALUATORS, target="0.9")
        self.finish_with(tone_1=[False])
        self.status(loop_id)
        self.finish_with(tone_1=[None], policy_1=[False])
        needs = self.status(loop_id)["needs"]

        [failed] = needs["failed_cases"]
        passing = needs["passing_cases"][0]
        self.assertEqual(failed["baseline_session_id"], passing["baseline_session_id"])
        self.assertEqual(needs["sessions"][0], {"session_id": failed["baseline_session_id"], "group": "inconsistent"})
        self.assertEqual((failed["run_number"], failed["failed_runs"], failed["scored_runs"]), (2, 1, 2))
        self.assertEqual((passing["run_number"], passing["passed"], passing["evaluations"]["tone@1"]["counts"]),
                         (1, True, False))

    def test_two_results_from_one_evaluator_one_pass_and_one_fail_give_a_fail(self):
        loop_id = self.control_with(policy_2=[True, False], tone_2=[True, None])
        detail = self.status(loop_id)
        self.assertEqual([case["case"] for case in detail["needs"]["failed_cases"]], ["Case 2"])
        evaluations = detail["needs"]["failed_cases"][0]["evaluations"]
        self.assertEqual((evaluations["policy@1"]["passed"], evaluations["tone@1"]["passed"]), (False, True))

    def test_the_loop_goes_on_without_an_evaluator_that_gave_no_verdict_in_the_control_experiment(self):
        loop_id = self.control_with(policy_1=[False], tone_1=[None], tone_2=[None, None])
        detail = self.status(loop_id)
        self.assertEqual(detail["next"]["action"], "needs_change")
        self.assertEqual([evaluator["ref"] for evaluator in detail["setup"]["evaluators"]], ["policy@1"])
        self.assertEqual(detail["experiments"][0]["removed_evaluators"], [{
            "evaluator": "tone@1",
            "reason": "It applies to no session of the cohort. In the Runs of the Control Experiment, "
                      "it gave an N/A for each session.",
        }])
        reply = self.propose(loop_id)
        self.assertEqual(reply.status_code, 201, reply.text)
        experiment = self.kitaru.experiments[reply.json()["experiment_id"]]
        self.assertEqual([evaluator["evaluator"] for evaluator in experiment["evaluators"]], ["policy"])
        self.finish_with()
        self.assertEqual(self.status(loop_id)["next"]["action"], "collect")
        self.assertEqual(self.outcomes(loop_id), [["complete", "complete"], ["complete", None]])
        self.assertEqual(list(self.evidence(loop_id, 1, 1)[0]["evaluations"]), ["policy@1"])

    def test_a_loop_in_which_no_evaluator_applies_ends_with_an_error(self):
        loop_id = self.started(**TWO_EVALUATORS)
        self.finish_with(policy_1=[None], policy_2=[None], tone_1=[None], tone_2=[None])
        detail = self.status(loop_id)
        self.assertEqual((detail["status"], detail["outcome"], detail["reason"]), (
            "failed", "error",
            "No evaluator applies to any session of the cohort. In the Runs of the Control Experiment, "
            "each evaluator gave an N/A for each session.",
        ))
        self.assertEqual(len(self.kitaru.requests_to("POST", RUNS)), 1)

    # SC-639: the Control Experiment records the evaluators that apply to no session also when the Loop ends there.

    def test_a_loop_that_is_already_passing_records_the_evaluator_that_applies_to_no_session(self):
        loop_id = self.control_with(tone_1=[None], tone_2=[None])
        detail = self.status(loop_id)
        self.assertEqual((detail["status"], detail["outcome"]), ("completed", "already_passing"))
        self.assertEqual(detail["experiments"][0]["removed_evaluators"], [TONE_APPLIES_TO_NO_SESSION])
        # The ended Loop keeps its settings, and the record starts no Run.
        self.assertEqual([evaluator["ref"] for evaluator in detail["setup"]["evaluators"]], ["policy@1", "tone@1"])
        self.assertEqual(len(self.kitaru.requests_to("POST", RUNS)), 2)
        self.assertEqual(self.outcomes(loop_id), [["complete", "complete"]])

    def test_a_loop_in_which_no_evaluator_applies_records_each_evaluator(self):
        loop_id = self.started(**TWO_EVALUATORS)
        self.finish_with(policy_1=[None], policy_2=[None], tone_1=[None], tone_2=[None])
        detail = self.status(loop_id)
        self.assertEqual((detail["status"], detail["outcome"]), ("failed", "error"))
        self.assertEqual(detail["experiments"][0]["removed_evaluators"], [
            {"evaluator": "policy@1", "reason": TONE_APPLIES_TO_NO_SESSION["reason"]}, TONE_APPLIES_TO_NO_SESSION,
        ])
        self.assertEqual([evaluator["ref"] for evaluator in detail["setup"]["evaluators"]], ["policy@1", "tone@1"])
        self.assertEqual(len(self.kitaru.requests_to("POST", RUNS)), 1)

    def test_an_incomplete_control_run_does_not_decide_which_evaluators_are_unused(self):
        loop_id = self.started(**TWO_EVALUATORS, target="0.9")
        # Each result of `policy` is an N/A, but `tone` is missing for Case 2: the Run is incomplete.
        self.finish_with(policy_1=[None], policy_2=[None], tone_1=[None], tone_2=[])
        self.assertEqual(self.status(loop_id)["experiments"][0]["removed_evaluators"], [])
        for _ in range(2):
            self.finish_with(tone_1=[None], tone_2=[None])
            self.status(loop_id)
        detail = self.status(loop_id)
        self.assertEqual((detail["status"], detail["outcome"]), ("completed", "already_passing"))
        self.assertEqual(detail["experiments"][0]["removed_evaluators"], [TONE_APPLIES_TO_NO_SESSION])
        self.assertEqual(self.outcomes(loop_id), [["incomplete", "complete", "complete"]])

    def test_a_loop_cancelled_in_the_control_experiment_keeps_the_record_of_its_completed_runs(self):
        loop_id = self.started(**TWO_EVALUATORS, target="0.9")
        self.finish_with(tone_1=[None], tone_2=[None])
        self.assertEqual(self.status(loop_id)["experiments"][0]["removed_evaluators"], [TONE_APPLIES_TO_NO_SESSION])
        reply = self.api.post(f"{LOOPS}/{loop_id}/cancel", headers=OWNER)
        self.assertEqual(reply.status_code, 200, reply.text)
        detail = self.status(loop_id)
        self.assertEqual((detail["status"], detail["outcome"]), ("cancelled", "stopped_by_user"))
        self.assertEqual(detail["experiments"][0]["removed_evaluators"], [TONE_APPLIES_TO_NO_SESSION])
        self.assertEqual([evaluator["ref"] for evaluator in detail["setup"]["evaluators"]], ["policy@1", "tone@1"])

    def test_a_run_with_a_missing_result_is_incomplete_with_a_reason_that_names_the_session_and_the_evaluator(self):
        loop_id = self.started(**TWO_EVALUATORS)
        self.finish_with(tone_2=[])
        detail = self.status(loop_id)
        result = detail["experiments"][0]["runs"][0]["result"]
        self.assertEqual((result["outcome"], result["run_error"]), (
            "incomplete", "The evaluation of `tone@1` for the session `Case 2` is missing after an error.",
        ))
        # The Run gets a retry.
        self.assertEqual(len(self.kitaru.requests_to("POST", RUNS)), 2)

    def test_the_loop_reads_no_evaluation_of_the_original_sessions(self):
        # The fake Kitaru holds no evaluation of the sessions of the cohort.
        loop_id = self.started(**TWO_EVALUATORS)
        self.finish_with()
        self.status(loop_id)
        run_ids = [run["run_id"] for run in self.stored(loop_id)["experiments"][0]["runs"]]
        reads = self.kitaru.requests_to("GET", "/api/v1/evaluations")
        self.assertEqual([json.loads(request.url.params["filter"]) for request in reads],
                         [{"field": "experiment_run_id", "op": "eq", "value": run_ids[0]}])
        starts = self.kitaru.requests_to("POST", RUNS)
        self.assertEqual({json.loads(request.content)["baseline_evaluation_mode"] for request in starts}, {"none"})


class EcrWithEachImage:
    """ECR whose agent image repository holds each image that the preflight asks for."""

    def describe_images(self, **request):
        return {"imageDetails": [{"imageDigest": image["imageDigest"]} for image in request["imageIds"]]}


class FargateLaunchTest(StepsTest):
    EXECUTOR = "fargate"

    def setUp(self):
        super().setUp()
        # An agent version that `evalve build` registered, so the preflight of a Loop on Fargate passes.
        self.kitaru.agent_versions[AGENT_VERSION_ID]["run_spec"]["env"] |= {
            "EVALVE_AGENT_IMAGE_DIGEST": "sha256:" + "f" * 64, "EVALVE_SUPERVISOR_CONTRACT_VERSION": "1",
        }

    def configure_fargate(self, ecs, **settings_overrides):
        clients = {"ecr": EcrWithEachImage(), "ecs": ecs}
        self.api = self.enterContext(client(self.kitaru, store=self.store, app_settings=FARGATE | settings_overrides,
                                            make_aws_client=lambda service, region, credentials: clients[service]))

    def start_with_a_refused_launch(self, stub: Stubber, body: dict, key: str) -> str:
        """Start a Loop while ECS refuses to launch its Loop task. Return the ID of the Loop, which has no Run in Kitaru."""
        stub.add_client_error("describe_task_definition", "ServerException", http_status_code=500)
        self.assertEqual(self.start(body, key=key).status_code, 503)
        return next(reversed(self.store._loops))

    def test_a_failed_task_launch_leaves_the_first_run_pending(self):
        lifecycle = SimpleNamespace(ensure_alive=AsyncMock(side_effect=StepUnavailable))
        with patch.object(self.api.app.state.loop_steps, "_loop_task_lifecycle", lifecycle, create=True):
            reply = self.start()

        lifecycle.ensure_alive.assert_awaited_once()
        self.assertEqual(reply.status_code, 503, reply.text)
        self.assertEqual(self.kitaru.requests_to("POST", RUNS), [])
        (loop_id,) = self.store._loops
        loop = self.stored(loop_id)
        self.assertEqual(loop["status"], "running")
        (run,) = loop["experiments"][0]["runs"]
        self.assertIsNone(run["run_id"])
        self.assertIsNone(run["start_sent_at"])
        self.assertIsNone(run["result"])

    def test_fargate_submission_reuses_only_a_usable_task(self):
        ecs = boto3.client("ecs", region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")
        self.configure_fargate(ecs)
        stub = self.enterContext(Stubber(ecs))
        cases = (
            ("starting without ARN", {}, 503),
            ("starting with ARN", {"task_arn": "task-arn"}, 200),
            ("alive without ARN", {"state": "alive"}, 200),
            ("alive past soft lifetime", {"state": "alive", "created_at": timedelta(days=2)}, 503),
            ("stale heartbeat", {"state": "alive", "last_poll_at": timedelta(minutes=1)}, 503),
        )
        for name, changes, expected_status in cases:
            with self.subTest(name=name):
                body = {"name": name}
                loop_id = self.start_with_a_refused_launch(stub, body, key=name)
                loop = self.stored(loop_id)
                self.store.add_loop_task(loop["owner_account_id"], loop_id, "test-hash")
                task = self.store._tasks[loop_id][-1]
                task["last_poll_at"] = task["created_at"]
                for field, value in changes.items():
                    task[field] = task[field] - value if isinstance(value, timedelta) else value
                if task["state"] == "alive":
                    task["first_poll_at"] = task["created_at"]
                if expected_status == 503:
                    # The task cannot be reused, so the start launches a new one, and ECS refuses it.
                    stub.add_client_error("describe_task_definition", "ServerException", http_status_code=500)
                reply = self.start(body, key=name)
                self.assertEqual(reply.status_code, expected_status, reply.text)
                stub.assert_no_pending_responses()

    def test_a_rejected_ecs_launch_is_retried_before_submitting_to_kitaru(self):
        digest = "sha256:" + "a" * 64
        family = "evalve-loop-task-" + "a" * 32
        definition_arn = f"arn:aws:ecs:us-east-1:123456789012:task-definition/{family}:1"
        task_arn = "arn:aws:ecs:us-east-1:123456789012:task/evalve/test-task"
        self.kitaru.agent_versions[AGENT_VERSION_ID]["run_spec"]["env"]["EVALVE_AGENT_IMAGE_DIGEST"] = digest
        ecs = boto3.client("ecs", region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")
        self.configure_fargate(ecs)
        stub = Stubber(ecs)
        requested_definition = {}
        launch_tokens = []
        secrets = []

        def register(**kwargs):
            (loop_id,) = self.store._loops
            task = self.store.latest_loop_task(loop_id)
            self.assertEqual((task["state"], task["task_definition_arn"]), ("starting", None))
            requested_definition.update(kwargs)
            return register_task_definition(**kwargs)

        def launch(**kwargs):
            (loop_id,) = self.store._loops
            task = self.store.latest_loop_task(loop_id)
            self.assertEqual(task["task_definition_arn"], definition_arn)
            self.assertEqual(self.kitaru.requests_to("POST", RUNS), [])
            self.assertEqual(kwargs["networkConfiguration"]["awsvpcConfiguration"]["assignPublicIp"], "ENABLED")
            self.assertEqual(set(kwargs["overrides"]), {"containerOverrides", "cpu", "memory"})
            self.assertEqual(kwargs["overrides"]["cpu"], "2048")
            self.assertEqual(kwargs["overrides"]["memory"], "8192")
            override, = kwargs["overrides"]["containerOverrides"]
            environment = {item["name"]: item["value"] for item in override["environment"]}
            self.assertEqual(len(environment), 8)
            self.assertEqual(environment["EVALVE_MAX_REPLAYS"], "2")
            self.assertEqual(environment["EVALVE_LOOP_ID"], loop_id)
            secret = environment["EVALVE_LOOP_TASK_SECRET"]
            self.assertEqual(task["secret_hash"], hash_secret(secret))
            launch_tokens.append(kwargs["clientToken"])
            secrets.append(secret)
            return run_task(**kwargs)

        register_task_definition = ecs.register_task_definition
        run_task = ecs.run_task
        stub.add_client_error("describe_task_definition", "ClientException", "Unable to describe task definition.",
                              expected_params={"taskDefinition": family})
        stub.add_response("register_task_definition", {"taskDefinition": {"taskDefinitionArn": definition_arn}}, None)
        stub.add_response("run_task", {"failures": [{"reason": "capacity"}]}, None)
        with stub, patch.object(ecs, "register_task_definition", side_effect=register), \
                patch.object(ecs, "run_task", side_effect=launch):
            self.assertEqual(self.start().status_code, 503)
            (loop_id,) = self.store._loops
            failed = self.store.latest_loop_task(loop_id)
            self.assertEqual((failed["state"], failed["task_arn"]), ("failed_start", None))
            self.assertFalse(self.store.accepts_loop_task(loop_id, failed["secret_hash"]))
            self.assertEqual(self.kitaru.requests_to("POST", RUNS), [])
            stub.add_response("describe_task_definition", {
                "taskDefinition": requested_definition | {"taskDefinitionArn": definition_arn},
            }, {"taskDefinition": family})
            stub.add_response("run_task", {"tasks": [{"taskArn": task_arn}]}, {
                "cluster": "evalve", "taskDefinition": definition_arn, "launchType": "FARGATE", "count": 1,
                "networkConfiguration": ANY, "clientToken": ANY, "tags": ANY, "overrides": ANY,
            })
            reply = self.start()
            self.assertEqual(reply.status_code, 200, reply.text)
            stub.assert_no_pending_responses()

        self.assertEqual(len(set(launch_tokens)), 2)
        self.assertEqual(len(set(secrets)), 2)
        attempt = self.store.latest_loop_task(loop_id)
        self.assertEqual((attempt["attempt"], attempt["task_arn"]), (2, task_arn))
        self.assertEqual(len(self.kitaru.requests_to("POST", RUNS)), 1)

    def test_registration_error_and_launch_timeout_leave_failed_attempts(self):
        digest = "sha256:" + "b" * 64
        family = "evalve-loop-task-" + "b" * 32
        definition_arn = f"arn:aws:ecs:us-east-1:123456789012:task-definition/{family}:1"
        self.kitaru.agent_versions[AGENT_VERSION_ID]["run_spec"]["env"]["EVALVE_AGENT_IMAGE_DIGEST"] = digest
        ecs = boto3.client("ecs", region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")
        self.configure_fargate(ecs)
        with Stubber(ecs) as stub, patch.object(ecs, "run_task", side_effect=ReadTimeoutError(endpoint_url="ecs")) as launch:
            stub.add_client_error("describe_task_definition", "ClientException", "Unable to describe task definition.")
            stub.add_client_error("register_task_definition", "ServerException", http_status_code=500)
            self.assertEqual(self.start().status_code, 503)
            launch.assert_not_called()
            (loop_id,) = self.store._loops
            first = self.store.latest_loop_task(loop_id)
            self.assertEqual((first["state"], first["task_definition_arn"]), ("failed_start", None))

            stub.add_client_error("describe_task_definition", "ClientException", "Unable to describe task definition.")
            stub.add_response("register_task_definition", {"taskDefinition": {"taskDefinitionArn": definition_arn}})
            self.assertEqual(self.start().status_code, 503)
            launch.assert_called_once()
            stub.assert_no_pending_responses()

        second = self.store.latest_loop_task(loop_id)
        self.assertEqual((second["state"], second["task_definition_arn"]), ("failed_start", definition_arn))
        self.assertIsNone(second["task_arn"])
        self.assertNotEqual(first["secret_hash"], second["secret_hash"])
        self.assertEqual(self.kitaru.requests_to("POST", RUNS), [])

    def test_only_a_driving_status_replaces_a_stale_task_for_the_open_run(self):
        digest = "sha256:" + "c" * 64
        family = "evalve-loop-task-" + "c" * 32
        definition_arn = f"arn:aws:ecs:us-east-1:123456789012:task-definition/{family}:1"
        task_arn = "arn:aws:ecs:us-east-1:123456789012:task/evalve/original"
        replacement_arn = "arn:aws:ecs:us-east-1:123456789012:task/evalve/replacement"
        self.kitaru.agent_versions[AGENT_VERSION_ID]["run_spec"]["env"]["EVALVE_AGENT_IMAGE_DIGEST"] = digest
        ecs = boto3.client("ecs", region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")
        self.configure_fargate(ecs, allow_task_size_override=True)
        size = {"cpu": 4096, "memory": 8192, "max_replays": 12}

        def poll(secret):
            return self.api.post(f"{LOOPS}/{loop_id}/task/poll", json={"contract_version": 1},
                                 headers={"Authorization": f"EvalveLoopTask {secret}"})

        with (Stubber(ecs) as stub,
              patch.object(ecs, "register_task_definition", wraps=ecs.register_task_definition) as register,
              patch.object(ecs, "run_task", wraps=ecs.run_task) as launch,
              patch("evalve_backend.fargate_loop_tasks.token_urlsafe", side_effect=["old-secret", "new-secret"])):
            stub.add_client_error("describe_task_definition", "ClientException", "Unable to describe task definition.")
            stub.add_response("register_task_definition", {"taskDefinition": {"taskDefinitionArn": definition_arn}})
            stub.add_response("run_task", {"tasks": [{"taskArn": task_arn}]})
            loop_id = self.started(task_size=size)
            run_id = self.latest_run()
            first_poll = poll("old-secret")
            self.assertEqual(first_poll.status_code, 200, first_poll.text)
            self.assertTrue(first_poll.json()["assignments"])

            first = self.store._tasks[loop_id][0]
            first["created_at"] -= timedelta(days=2)
            self.status(loop_id)
            self.assertEqual(len(self.store._tasks[loop_id]), 1)

            first["last_poll_at"] -= timedelta(minutes=1)
            self.status(loop_id, SESSION)
            self.assertEqual(first["state"], "alive")
            self.assertEqual(len(self.store._tasks[loop_id]), 1)

            stub.add_response("describe_tasks", {"tasks": [{"taskArn": task_arn, "lastStatus": "RUNNING"}]},
                              {"cluster": "evalve", "tasks": [task_arn]})
            stub.add_client_error("stop_task", "ServerException",
                                  expected_params={"cluster": "evalve", "task": task_arn})
            stub.add_response("describe_task_definition", {
                "taskDefinition": register.call_args.kwargs | {"taskDefinitionArn": definition_arn},
            }, {"taskDefinition": family})
            stub.add_response("run_task", {"tasks": [{"taskArn": replacement_arn}]})
            self.status(loop_id)
            stub.assert_no_pending_responses()

        register.assert_called_once()
        self.assertEqual(launch.call_count, 2)
        for call in launch.call_args_list:
            self.assertEqual(call.kwargs["taskDefinition"], definition_arn)
            overrides = call.kwargs["overrides"]
            self.assertEqual((overrides["cpu"], overrides["memory"]), ("4096", "8192"))
            environment = overrides["containerOverrides"][0]["environment"]
            self.assertIn({"name": "EVALVE_MAX_REPLAYS", "value": "12"}, environment)

        self.assertEqual(first["state"], "stopped")
        self.assertEqual(poll("old-secret").status_code, 401)
        self.assertEqual(poll("new-secret").json(), first_poll.json())
        replacement = self.store.latest_loop_task(loop_id)
        self.assertEqual((replacement["attempt"], replacement["task_arn"]), (2, replacement_arn))
        self.assertEqual((replacement["experiment_number"], replacement["run_number"]), (0, 1))
        self.assertEqual(list(self.kitaru.runs), [run_id])
        self.assertEqual(len(self.kitaru.requests_to("POST", RUNS)), 1)

    def test_cancel_settles_the_run_before_task_shutdown_and_worker_cleanup(self):
        ecs = boto3.client("ecs", region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")
        self.configure_fargate(ecs)
        cancel_route = r"/api/v1/experiment-runs/[^/]+/cancel"
        worker_route = r"/api/v1/workers/[^/]+"
        task_arn = "arn:aws:ecs:us-east-1:123456789012:task/evalve/original"
        secret = hash_secret("test-secret")

        for stop_fails in (False, True):
            with self.subTest(stop_fails=stop_fails), Stubber(ecs) as stub:
                name = f"Cancellation stop failure {stop_fails}"
                body = {"name": name}
                loop_id = self.start_with_a_refused_launch(stub, body, key=name)
                attempt = self.store.add_loop_task(self.stored(loop_id)["owner_account_id"], loop_id, secret)
                self.store.record_loop_task_arns(loop_id, attempt, task_arn=task_arn)
                self.store.record_poll(loop_id, secret, 1, self.store.latest_loop_task(loop_id)["created_at"])
                self.assertEqual(self.start(body, key=name).status_code, 200)
                run_id = self.latest_run()
                self.kitaru.requests.clear()

                for status in (503, 403):
                    self.kitaru.fail("POST", cancel_route, status)
                    failed = self.api.post(f"{LOOPS}/{loop_id}/cancel", headers=SESSION)
                    self.assertEqual(failed.status_code, 503, failed.text)
                    self.assertEqual(self.stored(loop_id)["status"], "running")
                    self.assertTrue(self.store.accepts_loop_task(loop_id, secret))
                    self.assertEqual(self.kitaru.requests_to("DELETE", worker_route), [])

                self.kitaru.requests.clear()
                params = {"cluster": "evalve", "task": task_arn}
                if stop_fails:
                    stub.add_client_error("stop_task", "ServerException", expected_params=params)
                else:
                    stub.add_response("stop_task", {"task": {"taskArn": task_arn}}, params)
                stop_task = ecs.stop_task

                def stop(**kwargs):
                    self.assertEqual(self.kitaru.runs[run_id]["status"], "canceled")
                    self.assertFalse(self.store.accepts_loop_task(loop_id, secret))
                    self.assertEqual(self.kitaru.requests_to("DELETE", worker_route), [])
                    return stop_task(**kwargs)

                with patch.object(ecs, "stop_task", side_effect=stop):
                    reply = self.api.post(f"{LOOPS}/{loop_id}/cancel", headers=SESSION)
                self.assertEqual((reply.status_code, reply.json()["status"]), (200, "cancelled"))
                self.assertEqual(self.store.latest_loop_task(loop_id)["state"], "stopped")
                self.assertEqual(len(self.kitaru.requests_to("POST", cancel_route)), 1)
                self.assertTrue(self.kitaru.requests_to("DELETE", worker_route))
                stub.assert_no_pending_responses()


    def test_collecting_the_final_run_stops_the_task_before_deleting_workers(self):
        ecs = boto3.client("ecs", region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")
        self.configure_fargate(ecs)
        body = {"n": 1, "k": 1}
        with Stubber(ecs) as stub:
            loop_id = self.start_with_a_refused_launch(stub, body, key="start")
        secret = hash_secret("test-secret")
        task_arn = "arn:aws:ecs:us-east-1:123456789012:task/evalve/original"
        attempt = self.store.add_loop_task(self.stored(loop_id)["owner_account_id"], loop_id, secret)
        self.store.record_loop_task_arns(loop_id, attempt, task_arn=task_arn)
        self.store.record_poll(loop_id, secret, 1, self.store.latest_loop_task(loop_id)["created_at"])
        self.assertEqual(self.start(body).status_code, 200)
        self.finish("pass")
        self.kitaru.requests.clear()
        worker_route = r"/api/v1/workers/[^/]+"
        stop_task = ecs.stop_task

        def stop(**kwargs):
            self.assertEqual(self.outcomes(loop_id), [["complete"]])
            self.assertEqual(self.stored(loop_id)["status"], "running")
            self.assertFalse(self.store.accepts_loop_task(loop_id, secret))
            self.assertEqual(self.kitaru.requests_to("DELETE", worker_route), [])
            return stop_task(**kwargs)

        with Stubber(ecs) as stub, patch.object(ecs, "stop_task", side_effect=stop):
            stub.add_response("stop_task", {"task": {"taskArn": task_arn}}, {"cluster": "evalve", "task": task_arn})
            detail = self.status(loop_id, SESSION)
            stub.assert_no_pending_responses()

        self.assertEqual((detail["status"], detail["outcome"]), ("completed", "already_passing"))
        self.assertTrue(self.kitaru.requests_to("DELETE", worker_route))
        self.assertEqual(self.kitaru.requests_to("POST", r"/api/v1/experiment-runs/[^/]+/cancel"), [])


    def test_wait_limit_stops_the_task_from_dashboard_status_or_propose(self):
        ecs = boto3.client("ecs", region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")
        self.configure_fargate(ecs)
        task_arn = "arn:aws:ecs:us-east-1:123456789012:task/evalve/waiting"
        secret = hash_secret("test-secret")
        for route in ("status", "propose"):
            with self.subTest(route=route), Stubber(ecs) as stub:
                # One Run is the whole Control Experiment, so the Loop asks for a change after it.
                body = {"name": f"Wait limit via {route}", "n": 1, "k": 1, "target": "0.9"}
                loop_id = self.start_with_a_refused_launch(stub, body, key=route)
                attempt = self.store.add_loop_task(self.stored(loop_id)["owner_account_id"], loop_id, secret)
                self.store.record_loop_task_arns(loop_id, attempt, task_arn=task_arn)
                self.store.record_poll(loop_id, secret, 1, self.store.latest_loop_task(loop_id)["created_at"])
                self.assertEqual(self.start(body, key=route).status_code, 200)
                self.finish("fail")
                self.assertEqual(self.status(loop_id, SESSION)["next"]["action"], "needs_change")
                self.store._loops[loop_id]["waiting_since"] -= timedelta(hours=25)
                launches = len(self.kitaru.requests_to("POST", RUNS))

                lock_loop = self.store.lock_loop

                def acquire(loop_id):
                    lock = lock_loop(loop_id)
                    if lock is not None:
                        self.store._loops[loop_id]["waiting_since"] += timedelta(hours=25)
                    return lock

                with patch.object(self.store, "lock_loop", side_effect=acquire):
                    self.assertEqual(self.status(loop_id, SESSION)["status"], "running")
                self.assertTrue(self.store.accepts_loop_task(loop_id, secret))
                self.store._loops[loop_id]["waiting_since"] -= timedelta(hours=25)

                stub.add_response("stop_task", {"task": {"taskArn": task_arn}}, {"cluster": "evalve", "task": task_arn})
                if route == "status":
                    self.assertEqual(self.status(loop_id, SESSION)["outcome"], "stopped_idle")
                else:
                    reply = self.propose(loop_id)
                    self.assertEqual(reply.status_code, 409, reply.text)
                    self.assertEqual(reply.json()["detail"], self.stored(loop_id)["reason"])
                stub.assert_no_pending_responses()
                self.assertEqual(self.end(loop_id), ("cancelled", "stopped_idle"))
                self.assertFalse(self.store.accepts_loop_task(loop_id, secret))
                self.assertEqual(self.store.latest_loop_task(loop_id)["state"], "stopped")
                self.assertEqual(len(self.kitaru.requests_to("POST", RUNS)), launches)


class RestartSafetyTest(StepsTest):
    def test_a_lost_submit_reply_is_retried_with_the_same_key(self):
        self.kitaru.lose_next_reply("POST", RUNS)
        self.assertEqual(self.start().status_code, 503)
        # Inside the key window the backend sends the same request again, and Kitaru answers with the run.
        reply = self.start()
        self.assertEqual(reply.status_code, 200, reply.text)
        first, second = self.kitaru.requests_to("POST", RUNS)
        self.assertEqual((first.headers["idempotency-key"], first.content), (second.headers["idempotency-key"], second.content))
        self.assertEqual(len(self.kitaru.runs), 1)

    def submit_started_ago(self, minutes):
        (loop,) = self.store._loops.values()
        run = loop["experiments"][-1]["runs"][-1]
        run["submit_started_at"] -= timedelta(minutes=minutes)
        if run["start_sent_at"] is not None:
            run["start_sent_at"] -= timedelta(minutes=minutes)

    def submit_started_16_minutes_ago(self):
        self.submit_started_ago(16)
        self.kitaru.expire_keys()

    def cancel(self):
        (loop_id,) = self.store._loops
        return self.api.post(f"{LOOPS}/{loop_id}/cancel", headers=OWNER)

    def test_a_call_after_the_key_expired_adopts_the_run_and_starts_no_second_run(self):
        self.kitaru.lose_next_reply("POST", RUNS)
        self.assertEqual(self.start().status_code, 503)
        self.submit_started_16_minutes_ago()
        reply = self.start()
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(len(self.kitaru.requests_to("POST", RUNS)), 1)
        (run_id,) = self.kitaru.runs
        self.assertEqual(self.stored(reply.json()["loop_id"])["experiments"][0]["runs"][0]["run_id"], run_id)

    def test_after_the_key_expired_two_runs_that_fit_fail_the_loop_instead_of_guessing(self):
        self.kitaru.lose_next_reply("POST", RUNS)
        self.assertEqual(self.start().status_code, 503)
        (ours,) = self.kitaru.runs
        self.kitaru.add_run(self.kitaru.runs[ours]["experiment_id"])
        self.submit_started_16_minutes_ago()
        reply = self.start()
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(self.end(reply.json()["loop_id"]), ("failed", "error"))
        self.assertIn("cannot tell which is its own", self.stored(reply.json()["loop_id"])["reason"])
        self.assertEqual(len(self.kitaru.requests_to("POST", RUNS)), 1)

    def test_a_cancel_after_a_start_that_never_reached_kitaru_starts_nothing(self):
        self.kitaru.fail("POST", RUNS, 503)
        self.assertEqual(self.start().status_code, 503)
        # One empty look right after the start proves nothing, so the cancel waits.
        self.assertEqual(self.cancel().status_code, 503)
        self.submit_started_ago(3)
        self.assertEqual(self.cancel().json()["status"], "cancelled")
        self.assertEqual(len(self.kitaru.requests_to("POST", RUNS)), 1)
        self.assertEqual(self.kitaru.runs, {})

    def test_a_cancel_waits_for_a_retried_start_that_timed_out(self):
        self.kitaru.fail("POST", RUNS, 503)
        self.assertEqual(self.start().status_code, 503)
        self.submit_started_ago(5)
        # A status call five minutes later sends the start again. It times out, but Kitaru creates the run late.
        self.kitaru.fail("POST", RUNS, 504)
        (loop_id,) = self.store._loops
        self.api.get(f"{LOOPS}/{loop_id}", headers=OWNER)
        self.assertEqual(self.cancel().status_code, 503)
        late = self.kitaru.add_run(self.stored(loop_id)["experiments"][0]["experiment_id"])["id"]
        self.assertEqual(self.cancel().json()["status"], "cancelled")
        self.assertEqual(self.kitaru.runs[late]["status"], "canceled")

    def test_a_cancel_stops_a_run_that_a_timed_out_start_creates_late(self):
        self.kitaru.fail("POST", RUNS, 504)
        self.assertEqual(self.start().status_code, 503)
        self.assertEqual(self.cancel().status_code, 503)
        (loop,) = self.store._loops.values()
        # Kitaru finishes the first request after the backend stopped waiting.
        late = self.kitaru.add_run(loop["experiments"][0]["experiment_id"])["id"]
        self.assertEqual(self.cancel().json()["status"], "cancelled")
        self.assertEqual(self.kitaru.runs[late]["status"], "canceled")

    def test_a_cancel_after_a_lost_start_reply_stops_the_run_without_sending_the_start_again(self):
        self.kitaru.lose_next_reply("POST", RUNS)
        self.assertEqual(self.start().status_code, 503)
        (ours,) = self.kitaru.runs
        (loop_id,) = self.store._loops
        self.assertEqual(self.api.post(f"{LOOPS}/{loop_id}/cancel", headers=OWNER).json()["status"], "cancelled")
        self.assertEqual(self.kitaru.runs[ours]["status"], "canceled")
        self.assertEqual(len(self.kitaru.requests_to("POST", RUNS)), 1)

    def test_a_cancel_after_the_key_expired_never_cancels_a_run_it_cannot_tell_apart(self):
        self.kitaru.lose_next_reply("POST", RUNS)
        self.assertEqual(self.start().status_code, 503)
        (ours,) = self.kitaru.runs
        theirs = self.kitaru.add_run(self.kitaru.runs[ours]["experiment_id"])["id"]
        self.submit_started_16_minutes_ago()
        (loop_id,) = self.store._loops
        self.assertEqual(self.api.post(f"{LOOPS}/{loop_id}/cancel", headers=OWNER).json()["status"], "cancelled")
        self.assertEqual(self.kitaru.runs[theirs]["status"], "running")

    def test_a_run_that_the_backend_did_not_start_is_ignored(self):
        loop_id = self.started()
        ours = self.latest_run()
        experiment_id = self.stored(loop_id)["experiments"][0]["experiment_id"]
        stranger = self.kitaru.add_run(experiment_id, agent_version_id="agent-version-1")["id"]
        self.kitaru.finish(stranger, "fail", cost="9.00")
        self.kitaru.runs[stranger]["status"] = "running"
        self.kitaru.finish(ours, "pass")
        self.status(loop_id)
        self.assertEqual(self.api.post(f"{LOOPS}/{loop_id}/cancel", headers=OWNER).status_code, 200)
        self.assertEqual(self.kitaru.runs[stranger]["status"], "running")
        run_ids = {run["run_id"] for run in self.stored(loop_id)["experiments"][0]["runs"]}
        self.assertNotIn(stranger, run_ids)
        self.assertEqual(self.status(loop_id)["spend"]["recorded_usd"], "0.08")

    def test_a_recorded_run_that_is_gone_counts_as_incomplete(self):
        loop_id = self.started()
        del self.kitaru.runs[self.latest_run()]
        detail = self.status(loop_id)
        self.assertEqual(self.outcomes(loop_id), [["incomplete", None]])
        self.assertEqual(detail["experiments"][0]["runs"][0]["result"]["run_status"], "missing")
        self.assertEqual(len(self.kitaru.requests_to("POST", RUNS)), 2)

    def test_a_run_that_is_gone_keeps_the_preflight_judge_warning(self):
        # Nothing was priced for the missing Run, so the warning from Preflight stays.
        loop_id = self.started(judge_models={"policy@1": "unknown-model"})
        del self.kitaru.runs[self.latest_run()]
        detail = self.status(loop_id)
        self.assertEqual(detail["experiments"][0]["runs"][0]["result"]["run_status"], "missing")
        self.assertIn("Judge cost is not included for evaluator policy@1: its model or price is unknown. "
                      "To include it, set `judge_models` or `judge_estimate_usd` when you start the next Loop.", detail["warnings"])

    def test_a_changed_run_spec_fails_the_loop(self):
        loop_id = self.started()
        self.kitaru.agent_versions[AGENT_VERSION_ID]["run_spec"]["env"]["OPENAI_MODEL"] = "gpt-other"
        self.finish("pass")
        detail = self.status(loop_id)
        self.assertEqual((detail["status"], detail["outcome"]), ("failed", "error"))
        self.assertIn("run spec changed", detail["reason"])
        self.assertEqual(len(self.kitaru.runs), 1)

    def test_an_experiment_that_someone_changed_fails_the_loop(self):
        loop_id = self.waiting_for_a_change()
        self.propose(loop_id)
        experiment_id = self.stored(loop_id)["experiments"][1]["experiment_id"]
        self.kitaru.experiments[experiment_id]["tool_policy"] = {"default": {"type": "passthrough"}}
        self.finish("pass")
        detail = self.status(loop_id)
        self.assertEqual((detail["status"], detail["outcome"]), ("failed", "error"))
        self.assertIn("no longer matches", detail["reason"])


class LoopResultTest(StepsTest):
    """The result of a Loop comes from the backend (sc-617). With n = 3 and k = 2, Case 1 fails each Run of the
    Control Experiment and Case 2 passes each, so the mean of the Control Experiment is 0.5. Each session costs
    $0.04 in each Run."""

    def experiment_1(self, *runs: str, **settings) -> str:
        """A Loop after its Control Experiment and one Run of Experiment 1 for each outcome. `worse` is a Run in
        which Case 1 passes and Case 2 fails."""
        loop_id = self.waiting_for_a_change(**{"n": 3, "max_experiments": 1} | settings)
        self.assertEqual(self.propose(loop_id).status_code, 201)
        for outcome in runs:
            if outcome == "worse":
                self.kitaru.finish(self.latest_run(), "pass", results={(1, "policy"): [False]})
            else:
                self.finish(outcome)
            self.status(loop_id)
        return loop_id

    def report(self, loop_id) -> dict:
        reply = self.api.get(f"{LOOPS}/{loop_id}/report", headers=OWNER)
        self.assertEqual(reply.status_code, 200, reply.text)
        return reply.json()

    def list_item(self) -> dict:
        reply = self.api.get(LOOPS, headers=TEAMMATE)
        self.assertEqual(reply.status_code, 200, reply.text)
        [item] = reply.json()["items"]
        return item

    def test_the_list_has_null_scores_until_the_control_has_a_score(self):
        loop_id = self.started()
        self.finish()
        self.status(loop_id)
        item = self.list_item()
        self.assertEqual((item["control_mean"], item["winner_mean"]), (None, None))

    def test_the_list_reports_the_winners_initial_mean_after_confirmation(self):
        loop_id = self.experiment_1("pass", "pass", "worse", target="0.67")
        detail = self.status(loop_id)
        initial_mean = "0.6666666666666666666666666667"
        self.assertEqual(detail["experiments"][1]["state"], "confirming")
        self.assertEqual(detail["experiments"][1]["mean"], initial_mean)
        item = self.list_item()
        self.assertEqual((item["control_mean"], item["winner_mean"]), ("0.5000", None))
        for _ in range(3):
            self.finish()
            detail = self.status(loop_id)
        self.assertEqual(detail["outcome"], "passed")
        self.assertEqual(detail["winner"]["confirmation_mean"], "1.0000")
        item = self.list_item()
        self.assertEqual((item["control_mean"], item["winner_mean"]), ("0.5000", initial_mean))

    def test_the_list_reports_the_control_score_when_control_already_passes(self):
        loop_id = self.waiting_for_a_change(target="0.50")
        self.assertEqual(self.end(loop_id), ("completed", "already_passing"))
        item = self.list_item()
        self.assertEqual((item["control_mean"], item["winner_mean"]), ("0.5000", None))

    def test_a_loop_that_ends_at_the_limit_on_experiments_names_the_best_experiment(self):
        # Case 1 passes 3 of 3 Runs (pass^2 1) and Case 2 passes 2 of 3 (pass^2 1/3): the mean is 0.6667.
        loop_id = self.experiment_1("pass", "pass", "worse")
        detail = self.status(loop_id)
        self.assertEqual((detail["outcome"], detail["winner"], detail["no_experiment_did_better"]),
                         ("max_experiments", None, False))
        best = {"experiment": 1, "experiment_id": detail["experiments"][1]["experiment_id"],
                "override": {"system_prompt": CHANGE["system_prompt"], "model": CONTROL_MODEL}, "change": CHANGE["change"],
                "mean": "0.6666666666666666666666666667", "runs": 3, "control_mean": "0.5000", "control_runs": 3,
                "system_prompt_omitted": False}
        self.assertEqual(detail["best_experiment"], best)
        self.assertEqual(self.report(loop_id)["best_experiment"], best)
        path = f"{LOOPS}/{loop_id}"
        compact = self.api.get(path, headers=OWNER, params={"compact": True}).json()
        self.assertEqual(compact["best_experiment"], best | {
            "override": {"model": CONTROL_MODEL}, "system_prompt_omitted": True,
        })
        self.assertTrue(compact["experiments"][1]["system_prompt_omitted"])
        self.assertFalse(compact["experiments"][0]["system_prompt_omitted"])
        prompt = self.api.get(f"{path}/experiments/1/prompt", headers=OWNER).json()
        self.assertEqual(prompt["system_prompt"], CHANGE["system_prompt"])
        item = self.list_item()
        self.assertEqual((item["control_mean"], item["winner_mean"]), ("0.5000", None))

    def test_a_loop_in_which_no_experiment_did_better_says_so_in_place_of_a_best_experiment(self):
        loop_id = self.experiment_1("fail", "fail", "fail")
        detail = self.status(loop_id)
        self.assertEqual((detail["outcome"], detail["best_experiment"], detail["no_experiment_did_better"]),
                         ("max_experiments", None, True))
        self.assertEqual(self.report(loop_id)["no_experiment_did_better"], True)

    def test_a_running_loop_names_its_best_experiment(self):
        loop_id = self.experiment_1("pass", "pass", "worse", max_experiments=2)
        self.assertEqual(self.status(loop_id)["best_experiment"]["experiment"], 1)

    def test_a_cancelled_loop_names_no_best_experiment(self):
        loop_id = self.experiment_1("pass", "pass", "worse", max_experiments=2)
        detail = self.api.post(f"{LOOPS}/{loop_id}/cancel", headers=OWNER).json()
        self.assertEqual((detail["outcome"], detail["best_experiment"], detail["no_experiment_did_better"]),
                         ("stopped_by_user", None, False))

    def test_a_loop_at_the_wait_limit_names_no_best_experiment(self):
        loop_id = self.experiment_1("pass", "pass", "worse", max_experiments=2)
        self.store._loops[loop_id]["waiting_since"] -= timedelta(hours=25)
        detail = self.status(loop_id)
        self.assertEqual((detail["outcome"], detail["best_experiment"]), ("stopped_idle", None))

    def test_each_experiment_lists_the_sessions_that_did_worse_than_in_the_control_experiment(self):
        loop_id = self.experiment_1("pass", "pass", "worse")
        control, experiment = self.status(loop_id)["experiments"]
        self.assertEqual((control["worse_sessions"], experiment["worse_sessions"]), ([], ["recorded-2"]))

    def test_each_session_of_an_experiment_has_its_cost_next_to_its_cost_in_the_control_experiment(self):
        loop_id = self.experiment_1("pass", "pass", "worse")
        experiment = self.status(loop_id)["experiments"][1]
        self.assertEqual([{key: session[key] for key in ("cost_usd", "cost_runs", "control_cost_usd", "control_cost_runs")}
                          for session in experiment["sessions"]],
                         [{"cost_usd": "0.12", "cost_runs": 3, "control_cost_usd": "0.12", "control_cost_runs": 3}] * 2)

    def test_the_answer_for_a_loop_gives_the_result_of_each_session_in_each_run(self):
        loop_id = self.waiting_for_a_change()
        expected = [
            {"session_id": "recorded-1", "result": "fail", "cost_usd": "0.04",
             "evaluations": {"policy@1": {"passed": False, "n_a": False, "counts": True}}},
            {"session_id": "recorded-2", "result": "pass", "cost_usd": "0.04",
             "evaluations": {"policy@1": {"passed": True, "n_a": False, "counts": True}}},
        ]
        self.assertEqual(self.status(loop_id)["experiments"][0]["runs"][0]["result"]["sessions"], expected)
        reply = self.api.get(f"{LOOPS}/{loop_id}/experiments/0/runs/1", headers=OWNER)
        self.assertEqual(reply.json()["result"]["sessions"], expected)

    def test_the_backend_writes_no_evalve_line_on_the_experiments_in_kitaru(self):
        loop_id = self.experiment_1("pass", "pass", "worse")
        self.assertEqual(self.end(loop_id), ("completed", "max_experiments"))
        descriptions = [experiment["description"] for experiment in self.kitaru.experiments.values()]
        self.assertEqual(descriptions, ["Round 0: Unchanged control", f"Round 1: {CHANGE['change']}"])
        self.assertEqual(self.kitaru.requests_to("PATCH", r"/api/v1/experiments/[^/]+"), [])


class CancelTest(StepsTest):
    def test_cancel_during_a_run_stops_it(self):
        loop_id = self.started()
        run_id = self.latest_run()
        reply = self.api.post(f"{LOOPS}/{loop_id}/cancel", headers=OWNER)
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual((reply.json()["status"], reply.json()["outcome"]), ("cancelled", "stopped_by_user"))
        self.assertEqual(self.kitaru.runs[run_id]["status"], "canceled")

    def test_cancel_while_waiting_for_a_change_calls_no_run(self):
        loop_id = self.waiting_for_a_change()
        self.kitaru.requests.clear()
        self.assertEqual(self.api.post(f"{LOOPS}/{loop_id}/cancel", headers=OWNER).json()["status"], "cancelled")
        self.assertEqual(self.kitaru.requests_to("POST", r"/api/v1/experiment-runs/[^/]+/cancel"), [])


class IdleLimitTest(StepsTest):
    def waiting(self, hours) -> str:
        loop_id = self.waiting_for_a_change()
        self.store._loops[loop_id]["waiting_since"] -= timedelta(hours=hours)
        return loop_id

    def test_a_status_call_after_24_hours_stops_the_loop(self):
        detail = self.status(self.waiting(25))
        self.assertEqual((detail["status"], detail["outcome"]), ("cancelled", "stopped_idle"))

    def test_a_change_after_the_limit_is_refused_and_starts_no_run(self):
        loop_id = self.waiting(25)
        self.assertEqual(self.propose(loop_id).status_code, 409)
        self.assertEqual(self.end(loop_id), ("cancelled", "stopped_idle"))
        self.assertEqual(len(self.kitaru.runs), 2)
        self.assertEqual(len(self.kitaru.experiments), 1)

    def test_a_change_before_the_limit_clears_the_wait(self):
        loop_id = self.waiting(23)
        self.assertEqual(self.propose(loop_id).status_code, 201)
        self.assertIsNone(self.stored(loop_id)["waiting_since"])
        self.assertEqual(len(self.kitaru.runs), 3)


class TargetAtStartTest(StepsTest):
    """A fixed start-time target leaves only the wait for the first change (sc-646)."""

    def control(self, *outcomes, **settings) -> str:
        """Start a Loop and play its Control Experiment, one Run for each outcome (n is 2)."""
        loop_id = self.started(**settings)
        for outcome in outcomes:
            self.finish(outcome)
            self.status(loop_id)
        return loop_id

    def older(self, loop_id, hours) -> None:
        self.store._loops[loop_id]["waiting_since"] -= timedelta(hours=hours)

    def test_a_loop_below_the_default_target_asks_for_its_first_change_immediately(self):
        loop_id = self.control("pass", "fail")
        detail = self.status(loop_id)
        self.assertEqual(detail["next"]["action"], "needs_change")
        self.assertEqual(Decimal(detail["setup"]["effective_target"]), Decimal("0.88"))
        self.assertIsNotNone(detail["needs"]["idle_deadline"])
        self.assertEqual(detail["experiments"][0]["mean"], "0.5000")
        self.assertEqual([session["group"] for session in detail["experiments"][0]["sessions"]],
                         ["inconsistent", "consistent_pass"])
        self.assertEqual((len(self.kitaru.runs), len(self.kitaru.experiments)), (2, 1))
        self.assertEqual(self.propose(loop_id).status_code, 201)
        self.assertEqual(len(self.kitaru.runs), 3)

    def test_each_experiment_shows_its_state_its_mean_and_each_session(self):
        loop_id = self.control("pass")
        running = self.status(loop_id)["experiments"][0]
        self.assertEqual((running["state"], running["mean"]), ("running", None))
        self.assertEqual(running["sessions"][0], {"session_id": "recorded-1", "counts": True, "passes": 1, "runs": 1,
                                                  "pass_k": None, "group": None, "cost_usd": "0.04", "cost_runs": 1,
                                                  "control_cost_usd": "0.04", "control_cost_runs": 1})
        self.finish("fail")
        complete = self.status(loop_id)["experiments"][0]
        self.assertEqual((complete["state"], complete["mean"]), ("complete", "0.5000"))
        self.assertEqual(complete["sessions"], [
            {"session_id": "recorded-1", "counts": True, "passes": 1, "runs": 2, "pass_k": "0.0000", "group": "inconsistent",
             "cost_usd": "0.08", "cost_runs": 2, "control_cost_usd": "0.08", "control_cost_runs": 2},
            {"session_id": "recorded-2", "counts": True, "passes": 2, "runs": 2, "pass_k": "1.0000", "group": "consistent_pass",
             "cost_usd": "0.08", "cost_runs": 2, "control_cost_usd": "0.08", "control_cost_runs": 2},
        ])
        self.assertEqual([run["result"]["outcome"] for run in complete["runs"]], ["complete", "complete"])
        self.assertEqual([run["result"]["passed"] for run in complete["runs"]], [2, 1])

    def test_the_first_change_deadline_starts_at_the_final_control_collect_and_does_not_restart(self):
        loop_id = self.control("pass", "fail")
        loop = self.stored(loop_id)
        self.assertEqual(loop["waiting_since"], loop["experiments"][0]["runs"][-1]["collected_at"])
        self.older(loop_id, 23)
        waiting_since = self.stored(loop_id)["waiting_since"]
        for headers in (OWNER, SESSION):
            detail = self.status(loop_id, headers)
            self.assertEqual(detail["next"]["action"], "needs_change")
            self.assertEqual(self.stored(loop_id)["waiting_since"], waiting_since)
        self.older(loop_id, 1.5)
        detail = self.status(loop_id)
        self.assertEqual((detail["status"], detail["outcome"]), ("cancelled", "stopped_idle"))
        self.assertEqual(detail["reason"], "The Loop waited more than 24 hours for a change.")
        self.assertEqual(detail["experiments"][0]["mean"], "0.5000")

    def test_a_control_experiment_that_reaches_the_target_from_the_start_is_already_passing(self):
        loop_id = self.control("pass", "fail", target="0.5")
        self.assertEqual(self.end(loop_id), ("completed", "already_passing"))
        self.assertEqual(len(self.kitaru.runs), 2)

    def test_a_control_experiment_with_a_mean_of_1_is_already_passing_with_no_target(self):
        loop_id = self.control("pass", "pass")
        self.assertEqual(self.end(loop_id), ("completed", "already_passing"))


class SafetyLimitTest(StepsTest):
    def test_two_incomplete_runs_in_a_row_fail_the_loop_and_start_no_third(self):
        loop_id = self.started()
        self.finish("incomplete")
        self.status(loop_id)
        self.finish("incomplete")
        detail = self.status(loop_id)
        self.assertEqual((detail["status"], detail["outcome"]), ("failed", "error"))
        self.assertEqual(detail["reason"], "Two Runs in a row could not be scored.")
        self.assertEqual(len(self.kitaru.runs), 2)

    def test_two_incomplete_runs_end_a_later_experiment_and_two_such_experiments_end_the_loop(self):
        loop_id = self.waiting_for_a_change(budget_usd="5.00")
        for number, prompt in ((1, "Cite the refund rule."), (2, "Cite the refund rule and the date.")):
            reply = self.propose(loop_id, CHANGE | {"experiment": number, "system_prompt": prompt})
            self.assertEqual(reply.status_code, 201, reply.text)
            self.finish("incomplete")
            self.status(loop_id)
            self.finish("incomplete")
            detail = self.status(loop_id)
            self.assertEqual(detail["experiments"][number]["state"], "incomplete")
            if number == 1:
                self.assertEqual((detail["next"]["action"], detail["next"]["experiment"]), ("needs_change", 2))
                self.assertIsNotNone(self.stored(loop_id)["waiting_since"])
        self.assertEqual((detail["status"], detail["outcome"]), ("failed", "error"))
        self.assertEqual(detail["reason"], loop_rules.TWO_EXPERIMENTS_INCOMPLETE)
        self.assertEqual(len(self.kitaru.runs), 6)

    def test_two_incomplete_confirmation_runs_end_the_experiment_and_not_the_loop(self):
        loop_id = self.waiting_for_a_change()
        self.assertEqual(self.propose(loop_id).status_code, 201)
        for outcome in ("pass", "pass"):
            self.finish(outcome)
            self.status(loop_id)
        self.assertEqual(self.status(loop_id)["experiments"][1]["state"], "confirming")
        self.finish("incomplete")
        self.status(loop_id)
        self.finish("incomplete")
        detail = self.status(loop_id)
        self.assertEqual(detail["status"], "running")
        self.assertEqual((detail["next"]["action"], detail["next"]["experiment"]), ("needs_change", 2))
        self.assertEqual(detail["experiments"][1]["state"], "incomplete")
        self.assertEqual(self.stored(loop_id)["experiments"][1]["state"], "incomplete")
        self.assertEqual(len(self.kitaru.runs), 6)

    def test_the_change_of_an_experiment_that_incomplete_runs_ended_cannot_be_tried_again(self):
        loop_id = self.waiting_for_a_change()
        self.assertEqual(self.propose(loop_id).status_code, 201)
        self.finish("incomplete")
        self.status(loop_id)
        self.finish("incomplete")
        self.status(loop_id)
        reply = self.propose(loop_id, CHANGE | {"experiment": 2})
        self.assertEqual(reply.status_code, 422, reply.text)
        self.assertIn("already been tried", reply.text)

    def test_a_run_that_would_exceed_the_budget_does_not_start(self):
        loop_id = self.started(budget_usd="0.15")
        self.finish("pass")
        detail = self.status(loop_id)
        self.assertEqual((detail["status"], detail["outcome"]), ("completed", "budget_reached"))
        self.assertIn("exceed the budget", detail["reason"])
        self.assertEqual(len(self.kitaru.runs), 1)

    def test_a_control_run_over_the_budget_is_refused_at_start(self):
        reply = self.start({"budget_usd": "0.05"})
        self.assertEqual(reply.status_code, 422)
        self.assertIn("exceed the budget", reply.json()["detail"])
        self.assertEqual(self.kitaru.runs, {})

    def test_a_run_with_a_null_cost_is_accounted_at_its_estimate(self):
        loop_id = self.started()
        self.finish("pass", cost=None)
        spend = self.status(loop_id)["spend"]
        self.assertEqual((Decimal(spend["recorded_usd"]), Decimal(spend["accounted_usd"])), (Decimal(0), Decimal("0.10")))


class RunJudgeCostTest(unittest.TestCase):
    def test_only_judge_evaluations_of_result_sessions_are_charged(self):
        evidence = RunEvidence(
            replays=[{"result_session_id": "replay-result"}],
            evaluations=[
                {"session_id": "replay-result", "evaluator_version_id": version}
                for version in ("judge", "unknown", "deterministic")
            ] + [{"session_id": "other", "evaluator_version_id": "judge"}],
            sessions={"replay-result": {"tokens": {"input_tokens": 100, "output_tokens": 25}, "llm_call_count": 1}},
        )
        state = {
            "config": {"judge_models": {"judge@1": "gpt-4o", "unknown@1": "unknown-model"}},
            "preflight": {},
            "evaluators": [{"evaluator": name, "version": 1, "version_id": name}
                           for name in ("judge", "unknown", "deterministic")],
        }
        recorded, estimate, unknown, evaluated, matched, incomplete = _run_judge_cost(evidence, state, {}, {})
        self.assertEqual(recorded, 0)
        self.assertEqual(unknown, ["unknown@1"])
        self.assertEqual(evaluated, ["deterministic@1", "judge@1", "unknown@1"])
        # One evaluator task can write several named results for a session: the Judge ran once.
        evidence.evaluations.append({"session_id": "replay-result", "evaluator_version_id": "judge"})
        self.assertEqual(_run_judge_cost(evidence, state, {}, {}), (recorded, estimate, ["unknown@1"], evaluated, matched, incomplete))
        evidence.evaluations.pop()
        with patch("evalve_backend.steps.judge_cost", return_value=Decimal("0.1")) as cost:
            _run_judge_cost(evidence, state, {}, {})
        self.assertEqual(cost.call_count, 3)
        self.assertGreater(estimate, 0)


    def test_unpriced_earlier_attempts_use_fallback_even_with_a_priced_final_attempt(self):
        task_id = str(uuid4())
        row = {"session_id": "result", "evaluator_version_id": "judge", "task_id": task_id}
        evidence = RunEvidence(replays=[{"result_session_id": "result"}], evaluations=[row, row], sessions={})
        state = {
            "preflight": {},
            "evaluators": [{"evaluator": "judge", "version": 1, "version_id": "judge"}],
        }
        call = {"provider": "openai", "model": "gpt-4.1", "input_tokens": 25000, "output_tokens": 10000}
        unpriced = [call | {"model": "unknown-model"}]
        reports = {(task_id, 1): unpriced, (task_id, 2): unpriced, (task_id, 3): [call]}

        for config, estimated, unknown in (({}, Decimal(0), ["judge@1"]),
                                           ({"judge_estimate_usd": "0.05"}, Decimal("0.10"), [])):
            with self.subTest(config=config):
                self.assertEqual(_run_judge_cost(evidence, state | {"config": config}, reports, {task_id: 3}),
                                 (Decimal("0.13"), estimated, unknown, ["judge@1"], {UUID(task_id)}, bool(unknown)))
        # A reported but unpriceable final attempt needs one estimate, just like an absent final report.
        state["config"] = {"judge_estimate_usd": "0.05"}
        reports[task_id, 3] = unpriced
        self.assertEqual(_run_judge_cost(evidence, state, reports, {task_id: 3}),
                         (Decimal(0), Decimal("0.15"), [], ["judge@1"], {UUID(task_id)}, False))


class ModelSpendTest(StepsTest):
    def test_boolean_and_numeric_settings_keep_separate_verdicts_and_judge_estimates(self):
        for flag, number in ((False, 0), (True, 1)):
            with self.subTest(flag=flag):
                params = {"rules": [{"strict": flag}], "limit": 3}
                loop_id = self.started(key=str(flag), name=f"Typed params {flag}", n=1, k=1,
                                       judge_estimate_usd="0.15", judge_models={"policy@1": "unknown-model"},
                                       evaluators=[{"ref": "policy@1", "params": params}])
                run_id = self.latest_run()
                self.finish("fail")
                passed = next(row for row in self.kitaru.evaluations.values()
                              if row["experiment_run_id"] == run_id and row["passed"])
                passed["evaluator_params"] = {"limit": 3, "rules": [{"strict": flag}]}
                other_id = str(uuid4())
                self.kitaru.evaluations[other_id] = passed | {
                    "id": other_id, "task_id": str(uuid4()), "passed": False,
                    "evaluator_params": {"limit": 3, "rules": [{"strict": number}]},
                }

                result = self.status(loop_id)["experiments"][0]["runs"][0]["result"]
                self.assertEqual((result["passed"], result["failed"], Decimal(result["judge_estimate_usd"])),
                                 (1, 1, Decimal("0.30")))

    def test_submitted_evaluator_params_match_verdicts_and_keep_unreported_judge_cost_in_the_budget(self):
        params = {"optional": None, "rules": [None, {"strict": False, "threshold": None}]}
        loop_id = self.started(n=2, k=1, budget_usd="0.65", control_estimate_usd="0.10",
                               judge_estimate_usd="0.15", judge_models={"policy@1": "unknown-model"},
                               evaluators=[{"ref": "policy@1", "params": params}])
        self.finish("fail", cost="0.005")
        passed = next(row for row in self.kitaru.evaluations.values() if row["passed"])
        self.assertEqual(passed["evaluator_params"], {"rules": [None, {"strict": False}]})
        self.kitaru.evaluations["other-settings"] = passed | {
            "id": "other-settings", "task_id": str(uuid4()), "passed": False,
            "evaluator_params": {"rules": [None, {"strict": True}]},
        }

        detail = self.status(loop_id)
        result = detail["experiments"][0]["runs"][0]["result"]
        self.assertEqual((result["outcome"], result["passed"], result["failed"]), ("complete", 1, 1))
        self.assertEqual(Decimal(result["judge_estimate_usd"]), Decimal("0.30"))
        self.assertEqual(Decimal(detail["spend"]["accounted_usd"]), Decimal("0.31"))
        self.assertEqual(detail["outcome"], "budget_reached")
        self.assertEqual(len(self.kitaru.requests_to("POST", RUNS)), 1)

    def test_zero_token_judge_reports_keep_the_estimate_and_stop_the_next_run(self):
        loop_id = self.started(n=2, k=1, budget_usd="0.65", control_estimate_usd="0.10",
                               judge_estimate_usd="0.15", judge_models={"policy@1": "unknown-model"})
        self.finish("fail", cost="0.005")
        call = {"call_id": "empty-usage", "provider": "openai", "model": "gpt-4.1",
                "input_tokens": 0, "output_tokens": 0}
        for verdict in self.kitaru.evaluations.values():
            task_id = str(uuid4())
            verdict["task_id"] = task_id
            self.kitaru.tasks[task_id] = {"id": task_id, "kind": "evaluator", "attempt": 1}
            credential = fake_task_credential(task_id, 1)
            self.kitaru.task_credentials[credential] = task_id
            reply = self.api.post(f"/evalve/v1/evaluator-tasks/{task_id}/usage", json={"calls": [call]},
                                  headers={"Authorization": credential})
            self.assertEqual(reply.status_code, 204, reply.text)

        detail = self.status(loop_id)
        self.assertEqual(Decimal(detail["spend"]["judge_recorded_usd"]), Decimal(0))
        self.assertEqual(Decimal(detail["spend"]["judge_estimate_usd"]), Decimal("0.30"))
        self.assertEqual(Decimal(detail["spend"]["accounted_usd"]), Decimal("0.31"))
        self.assertEqual(detail["outcome"], "budget_reached")
        self.assertEqual(len(self.kitaru.requests_to("POST", RUNS)), 1)

    def test_cache_write_lifetime_changes_whether_the_next_run_fits_the_budget(self):
        for hourly, expected_cost, expected_runs in ((0, "0.390", 2), (100000, "0.615", 1)):
            with self.subTest(hourly=hourly):
                loop_id = self.started(key=str(hourly), name=f"Cache writes {hourly}", n=2, k=1,
                                       budget_usd="1.00", control_estimate_usd="0.10")
                run_id = self.latest_run()
                self.kitaru.finish(run_id, "fail", cost="0.005")
                verdict = next(row for row in self.kitaru.evaluations.values() if row["experiment_run_id"] == run_id)
                task_id = str(uuid4())
                verdict["task_id"] = task_id
                self.kitaru.tasks[task_id] = {"id": task_id, "kind": "evaluator", "attempt": 1}
                credential = fake_task_credential(task_id, 1)
                self.kitaru.task_credentials[credential] = task_id
                call = {"call_id": "sonnet", "provider": "anthropic", "model": "claude-sonnet-4-5",
                        "input_tokens": 100000, "cache_write_input_tokens": 100000, "output_tokens": 1000}
                if hourly:
                    call["cache_write_1h_input_tokens"] = hourly
                reply = self.api.post(f"/evalve/v1/evaluator-tasks/{task_id}/usage", json={"calls": [call]},
                                      headers={"Authorization": credential})
                self.assertEqual(reply.status_code, 204, reply.text)
                detail = self.status(loop_id)
                self.assertEqual(Decimal(detail["spend"]["judge_recorded_usd"]), Decimal(expected_cost))
                self.assertEqual(detail["runs"]["used"], expected_runs)
                if hourly:
                    self.assertEqual(detail["outcome"], "budget_reached")

    def test_requeued_judges_use_each_calls_rate_with_and_without_a_verdict(self):
        loop_id = self.started(n=1, k=1)
        self.kitaru.finish(self.latest_run(), results={(1, "policy"): []})
        before, after = "2026-03-12T23:59:00Z", "2026-03-13T00:01:00Z"
        [verdict] = self.kitaru.evaluations.values()
        verdict["created"] = after
        call = {"call_id": "opus", "provider": "vertex", "model": "claude-opus-4-6",
                "input_tokens": 300000, "output_tokens": 1000}
        for old_id, task in list(self.kitaru.tasks.items()):
            if task["kind"] != "evaluator":
                continue
            task_id = str(uuid4())
            del self.kitaru.tasks[old_id]
            task.update(id=task_id, updated=after)
            self.kitaru.tasks[task_id] = task
            if task["status"] == "completed":
                verdict["task_id"] = task_id
            for attempt, timestamp in enumerate((before, after), start=1):
                task["attempt"] = attempt
                credential = fake_task_credential(task_id, attempt)
                self.kitaru.task_credentials[credential] = task_id
                response = self.api.post(f"/evalve/v1/evaluator-tasks/{task_id}/usage",
                                         json={"calls": [call | {"started_at": timestamp}]},
                                         headers={"Authorization": credential})
                self.assertEqual(response.status_code, 204, response.text)
        result = self.status(loop_id)["experiments"][0]["runs"][0]["result"]
        self.assertEqual(result["outcome"], "incomplete")
        self.assertEqual(Decimal(result["judge_recorded_usd"]), 2 * (Decimal("3.0375") + Decimal("1.525")))

    def test_collection_charges_requeued_attempts_and_estimates_an_unmetered_final_attempt(self):
        loop_id = self.started(judge_models={"policy@1": "gpt-4.1"})
        self.kitaru.finish(self.latest_run(), "pass", cost="0.02", results={(0, "policy"): [True, None]})
        first, second, third = self.kitaru.evaluations.values()
        self.assertEqual(first["session_id"], second["session_id"])
        task_id, other_task_id = str(uuid4()), str(uuid4())
        first["task_id"] = second["task_id"] = task_id
        third["task_id"] = other_task_id
        self.kitaru.tasks[task_id] = {"id": task_id, "kind": "evaluator", "attempt": 1}
        first_credential = fake_task_credential(task_id, 1)
        self.kitaru.task_credentials[first_credential] = task_id
        usage = {"call_id": "call-1", "provider": "openai", "model": "gpt-4.1",
                 "input_tokens": 10, "cached_input_tokens": 2, "output_tokens": 3}
        reply = self.api.post(f"/evalve/v1/evaluator-tasks/{task_id}/usage", json={"calls": [usage]},
                              headers={"Authorization": first_credential})
        self.assertEqual(reply.status_code, 204)
        self.kitaru.tasks[task_id]["attempt"] = 2
        credential = fake_task_credential(task_id, 2)
        self.kitaru.task_credentials[credential] = task_id
        calls = [usage | {"call_id": f"call-{index}"} for index in (2, 3)]
        for _ in range(2):
            reply = self.api.post(f"/evalve/v1/evaluator-tasks/{task_id}/usage", json={"calls": calls},
                                  headers={"Authorization": credential})
            self.assertEqual(reply.status_code, 204)
        self.kitaru.tasks[other_task_id] = {"id": other_task_id, "kind": "evaluator", "attempt": 2}
        other_credential = fake_task_credential(other_task_id, 2)
        self.kitaru.task_credentials[other_credential] = other_task_id
        self.store.record_judge_usage(UUID(other_task_id), 1, calls)
        incomplete = [usage, {"call_id": "call-2", "provider": "openai"}]
        reply = self.api.post(f"/evalve/v1/evaluator-tasks/{other_task_id}/usage", json={"calls": incomplete},
                              headers={"Authorization": other_credential})
        self.assertEqual(reply.status_code, 422)
        self.store.record_judge_usage(uuid4(), 1, [usage])
        detail = self.status(loop_id)
        run = detail["experiments"][0]["runs"][0]["result"]
        self.assertEqual(run["passed"], 2)
        # One historical call and two final calls for the first task, plus two historical calls for the second.
        metered = Decimal("0.000205")
        estimated = judge_cost({}, {"ref": "policy@1", "provider": None}, None,
                               {"judge_models": {"policy@1": "gpt-4.1"}})
        self.assertEqual(Decimal(run["judge_recorded_usd"]), metered)
        self.assertEqual(Decimal(run["judge_estimate_usd"]), estimated)
        self.assertEqual(Decimal(run["recorded_cost_usd"]), Decimal("0.04") + metered)
        self.assertEqual(Decimal(detail["spend"]["accounted_usd"]), Decimal("0.04") + metered + estimated)
        self.assertEqual(Decimal(detail["spend"]["judge_recorded_usd"]), metered)

    def test_an_entirely_unpriced_report_uses_the_run_estimate_for_the_budget(self):
        loop_id = self.started(n=2, k=1, budget_usd="0.15", control_estimate_usd="0.10")
        self.finish("fail", cost="0.005")
        verdict = next(iter(self.kitaru.evaluations.values()))
        task_id = uuid4()
        verdict["task_id"] = str(task_id)
        self.kitaru.tasks[str(task_id)] = {"id": str(task_id), "kind": "evaluator", "attempt": 1}
        self.store.record_judge_usage(task_id, 1, [{
            "call_id": "unpriced", "provider": "openai", "model": "unknown-model",
            "input_tokens": 1000, "output_tokens": 100,
        }])
        detail = self.status(loop_id)
        result = detail["experiments"][0]["runs"][0]["result"]
        self.assertEqual(result["outcome"], "complete")
        self.assertEqual(result["judge_cost_unknown"], ["policy@1"])
        self.assertTrue(result["cost_incomplete"])
        self.assertEqual(Decimal(detail["spend"]["accounted_usd"]), Decimal("0.10"))
        self.assertEqual(detail["outcome"], "budget_reached")
        self.assertEqual(detail["runs"]["used"], 1)

    def test_mixed_price_judge_reports_keep_known_spend_and_only_add_the_estimate_gap(self):
        for with_verdict, estimate, top_up in ((True, "0.03", "0"), (False, "0.18", "0.05"),
                                               (True, None, "0"), (False, None, "0")):
            with self.subTest(with_verdict=with_verdict, estimate=estimate):
                name = f"mixed-{with_verdict}-{estimate}"
                loop_id = self.started(key=name, name=name, n=1, k=1, target="1",
                                       judge_estimate_usd=estimate, control_estimate_usd="0.20")
                run_id = self.latest_run()
                self.kitaru.finish(run_id, cost="0.04", results={(0, "policy"): [True] if with_verdict else []})
                jobs = [key for key, job in self.kitaru.jobs.items() if job["experiment_run_id"] == run_id]
                task = next(row for row in self.kitaru.tasks.values()
                            if row["job_id"] == jobs[0] and row["kind"] == "evaluator")
                replay = next(row for row in self.kitaru.replays.values() if row["experiment_run_id"] == run_id)
                verdicts = [row for row in self.kitaru.evaluations.values() if row["experiment_run_id"] == run_id]
                task_id = str(uuid4())
                self.kitaru.tasks[task_id] = task | {
                    "id": task_id, "plugin_version_id": verdicts[-1]["evaluator_version_id"],
                    "input_session_id": replay["result_session_id"],
                }
                if with_verdict:
                    verdicts[0]["task_id"] = task_id
                call = {"call_id": "priced", "provider": "openai", "model": "gpt-4.1",
                        "input_tokens": 25000, "output_tokens": 10000}
                unpriced = call | {"call_id": "unpriced", "model": "unknown-model"}
                calls = [call, unpriced] if with_verdict else [unpriced, call]
                self.store.record_judge_usage(UUID(task_id), 1, calls)

                detail = self.status(loop_id)
                result = detail["experiments"][0]["runs"][0]["result"]
                self.assertEqual(result["outcome"], "complete" if with_verdict else "incomplete")
                self.assertEqual(Decimal(result["judge_recorded_usd"]), Decimal("0.13"))
                self.assertEqual(Decimal(result["judge_estimate_usd"]), Decimal(top_up))
                self.assertTrue(result["cost_incomplete"])
                self.assertEqual(result["judge_cost_unknown"], ["policy@1"] if estimate is None else [])
                self.assertEqual(Decimal(detail["spend"]["accounted_usd"]), Decimal("0.21") + Decimal(top_up))

    def test_incomplete_run_charges_a_reported_evaluator_task_without_a_verdict(self):
        loop_id = self.started(n=1, k=1, judge_models={"policy@1": "gpt-4.1"})
        self.kitaru.finish(self.latest_run(), results={(0, "policy"): [], (1, "policy"): [True]})
        failed_id, task = next((key, task) for key, task in self.kitaru.tasks.items()
                               if task["kind"] == "evaluator" and task["status"] == "failed")
        task_id = str(uuid4())
        del self.kitaru.tasks[failed_id]
        self.kitaru.tasks[task_id] = task | {"id": task_id, "status": "running"}
        credential = fake_task_credential(task_id, 1)
        self.kitaru.task_credentials[credential] = task_id
        usage = {"call_id": "failed-task-call", "provider": "openai", "model": "gpt-4.1",
                 "input_tokens": 25000, "output_tokens": 10000}
        reply = self.api.post(f"/evalve/v1/evaluator-tasks/{task_id}/usage", json={"calls": [usage]},
                              headers={"Authorization": credential})
        self.assertEqual(reply.status_code, 204, reply.text)
        self.kitaru.tasks[task_id]["status"] = "failed"
        completed_id, completed = next((key, row) for key, row in self.kitaru.tasks.items()
                                       if row["kind"] == "evaluator" and row["status"] == "completed")
        completed_task = str(uuid4())
        del self.kitaru.tasks[completed_id]
        self.kitaru.tasks[completed_task] = completed | {"id": completed_task}
        [verdict] = self.kitaru.evaluations.values()
        verdict["task_id"] = completed_task
        self.store.record_judge_usage(UUID(completed_task), 1, [usage | {"call_id": "completed-task-call"}])
        other_task = str(uuid4())
        self.kitaru.tasks[other_task] = task | {"id": other_task, "job_id": "another-run"}
        self.store.record_judge_usage(UUID(other_task), 1, [usage])
        detail = self.status(loop_id)
        result = detail["experiments"][0]["runs"][0]["result"]
        self.assertEqual(result["outcome"], "incomplete")
        self.assertEqual(Decimal(result["judge_recorded_usd"]), Decimal("0.26"))
        self.assertEqual(Decimal(result["recorded_cost_usd"]), Decimal("0.34"))
        self.assertEqual(Decimal(detail["spend"]["accounted_usd"]), Decimal("0.34"))

    def test_complete_run_charges_run_owned_reports_even_when_their_verdicts_do_not_match(self):
        loop_id = self.started(n=1, k=1, target="1")
        run_id = self.latest_run()
        self.finish("pass", cost="0.04")
        verdict = next(iter(self.kitaru.evaluations.values()))
        owned_task = next(task for task in self.kitaru.tasks.values() if task["kind"] == "evaluator")
        usage = {"call_id": "paid-call", "provider": "openai", "model": "gpt-4.1",
                 "input_tokens": 25000, "output_tokens": 10000}
        for suffix, fields, task in (
            ("matched", {}, owned_task),
            ("superseded", {"session_id": "superseded"}, owned_task),
            ("wrong-params", {"evaluator_params": {"strict": False}}, owned_task),
            ("foreign", {"evaluator_version_id": "another-version"}, owned_task | {"job_id": "another-run"}),
        ):
            task_id = str(uuid4())
            row_id = f"evaluation-{suffix}"
            self.kitaru.evaluations[row_id] = verdict | {"id": row_id, "task_id": task_id} | fields
            self.kitaru.tasks[task_id] = task | {"id": task_id}
            self.store.record_judge_usage(UUID(task_id), 1, [usage])

        detail = self.status(loop_id)
        result = detail["experiments"][0]["runs"][0]["result"]
        self.assertEqual(detail["outcome"], "already_passing")
        self.assertEqual(result["passed"], 2)
        self.assertEqual(Decimal(result["judge_recorded_usd"]), Decimal("0.39"))
        self.assertEqual(Decimal(result["recorded_cost_usd"]), Decimal("0.47"))
        self.assertTrue(result["cost_incomplete"])

    def test_unattributed_usage_on_an_incomplete_run_keeps_the_conservative_charge(self):
        for field, value, unknown in (
            ("plugin_version_id", "unknown-version", []),
            ("input_session_id", "unknown-session", ["policy@1"]),
        ):
            with self.subTest(field=field):
                loop_id = self.started(key=field, name=field, n=1, k=1, control_estimate_usd="0.20")
                run_id = self.latest_run()
                self.kitaru.finish(run_id, results={(0, "policy"): []})
                jobs = {key for key, job in self.kitaru.jobs.items() if job["experiment_run_id"] == run_id}
                failed_task = next(task for task in self.kitaru.tasks.values()
                                   if task["job_id"] in jobs and task["kind"] == "evaluator" and task["status"] == "failed")
                verdict = next(row for row in self.kitaru.evaluations.values() if row["experiment_run_id"] == run_id)
                replay = next(row for row in self.kitaru.replays.values()
                              if row["experiment_run_id"] == run_id and row["status"] == "failed")
                task_id = str(uuid4())
                self.kitaru.tasks[task_id] = failed_task | {
                    "id": task_id, "plugin_version_id": verdict["evaluator_version_id"],
                    "input_session_id": replay["result_session_id"], field: value,
                }
                self.store.record_judge_usage(UUID(task_id), 1, [{
                    "call_id": "unpriced", "provider": "openai", "model": "unknown-model",
                    "input_tokens": 10, "output_tokens": 1,
                }])

                detail = self.status(loop_id)
                result = detail["experiments"][0]["runs"][0]["result"]
                self.assertTrue(result["cost_incomplete"])
                self.assertEqual(result["judge_cost_unknown"], unknown)
                self.assertEqual(Decimal(detail["spend"]["accounted_usd"]), Decimal("0.20"))

    def test_unpriced_report_without_a_verdict_gets_an_estimate_or_warning(self):
        for config, estimate, unknown in (({}, Decimal(0), ["policy@1"]),
                                          ({"judge_estimate_usd": "0.03"}, Decimal("0.03"), [])):
            with self.subTest(config=config):
                loop_id = self.started(key=f"unpriced-{estimate}", name=f"Unpriced {estimate}", n=1, k=1, **config)
                run_id = self.latest_run()
                self.kitaru.finish(run_id, results={(0, "policy"): []})
                jobs = {key for key, job in self.kitaru.jobs.items() if job["experiment_run_id"] == run_id}
                failed_id, task = next(
                    (key, task) for key, task in self.kitaru.tasks.items()
                    if task["job_id"] in jobs and task["kind"] == "evaluator" and task["status"] == "failed"
                )
                replay = next(row for row in self.kitaru.replays.values()
                              if row["experiment_run_id"] == run_id and row["status"] == "failed")
                verdict = next(row for row in self.kitaru.evaluations.values() if row["experiment_run_id"] == run_id)
                task_id = uuid4()
                del self.kitaru.tasks[failed_id]
                self.kitaru.tasks[str(task_id)] = task | {
                    "id": str(task_id), "plugin_version_id": verdict["evaluator_version_id"],
                    "input_session_id": replay["result_session_id"],
                }
                self.store.record_judge_usage(task_id, 1, [{
                    "call_id": "unpriced-call", "provider": "openai", "model": "unknown-model",
                    "input_tokens": 10, "output_tokens": 1,
                }])
                detail = self.status(loop_id)
                result = detail["experiments"][0]["runs"][0]["result"]
                self.assertEqual(result["outcome"], "incomplete")
                self.assertEqual(Decimal(result["judge_estimate_usd"]), estimate)
                self.assertEqual(result["judge_cost_unknown"], unknown)
                self.assertEqual(detail["spend"]["judge_cost_unknown"], unknown)

    def test_unavailable_metering_attempts_still_collect_the_verdict_with_an_estimate(self):
        for fault in ("refused", "malformed_row", "malformed_page"):
            with self.subTest(fault=fault):
                loop_id = self.started(key=fault, n=1, k=1, target="1", judge_estimate_usd="0.03",
                                       control_estimate_usd="0.20")
                run_id = self.latest_run()
                self.kitaru.finish(run_id, cost="0.04")
                row = next(row for row in self.kitaru.evaluations.values() if row["experiment_run_id"] == run_id)
                task_id = uuid4()
                row["task_id"] = str(task_id)
                task = {"id": str(task_id), "kind": "evaluator"}
                if fault != "malformed_row":
                    task["attempt"] = 1
                if fault == "refused":
                    self.kitaru.fail("GET", "/api/v1/tasks", 422)
                elif fault == "malformed_page":
                    self.kitaru.answer_once("GET", "/api/v1/tasks", httpx.Response(200, json={}))
                self.kitaru.tasks[str(task_id)] = task
                usage = {"call_id": "paid-call", "provider": "openai", "model": "gpt-4.1",
                         "input_tokens": 25000, "output_tokens": 10000}
                self.store.record_judge_usage(task_id, 1, [usage])
                detail = self.status(loop_id)
                result = detail["experiments"][0]["runs"][0]["result"]
                self.assertEqual(detail["outcome"], "already_passing")
                self.assertEqual(result["outcome"], "complete")
                self.assertEqual(Decimal(result["judge_estimate_usd"]), Decimal("0.03"))
                self.assertEqual(Decimal(result["judge_recorded_usd"]), Decimal(0))
                self.assertTrue(result["cost_incomplete"])
                self.assertEqual(Decimal(detail["spend"]["accounted_usd"]), Decimal("0.20"))

    def test_missing_judge_task_keeps_confirmed_spend_and_uses_the_conservative_run_charge(self):
        loop_id = self.started(n=1, k=1, target="1", judge_estimate_usd="0.03", control_estimate_usd="0.25")
        self.finish("pass", cost="0.04")
        confirmed, missing = self.kitaru.evaluations.values()
        usage = {"call_id": "paid-call", "provider": "openai", "model": "gpt-4.1",
                 "input_tokens": 25000, "output_tokens": 10000}
        for row in (confirmed, missing):
            task_id = uuid4()
            row["task_id"] = str(task_id)
            self.store.record_judge_usage(task_id, 1, [usage])
        self.kitaru.tasks[confirmed["task_id"]] = {"id": confirmed["task_id"], "kind": "evaluator", "attempt": 1}

        detail = self.status(loop_id)
        result = detail["experiments"][0]["runs"][0]["result"]
        self.assertEqual(detail["outcome"], "already_passing")
        self.assertEqual(result["outcome"], "complete")
        self.assertEqual(Decimal(result["judge_recorded_usd"]), Decimal("0.13"))
        self.assertEqual(Decimal(result["judge_estimate_usd"]), Decimal("0.03"))
        self.assertTrue(result["cost_incomplete"])
        self.assertEqual(Decimal(detail["spend"]["accounted_usd"]), Decimal("0.25"))

    def test_a_malformed_sibling_task_preserves_confirmed_spend_and_stops_the_next_run(self):
        for with_verdict in (True, False):
            with self.subTest(with_verdict=with_verdict):
                loop_id = self.started(key=str(with_verdict), name=f"Mixed tasks {with_verdict}", n=2, k=1,
                                       budget_usd="0.30", control_estimate_usd="0.10", judge_estimate_usd="0.03")
                run_id = self.latest_run()
                self.kitaru.finish(run_id, cost="0.005", results={(0, "policy"): [False] if with_verdict else []})
                job = next(job for job in self.kitaru.jobs.values() if job["experiment_run_id"] == run_id)
                valid = {"id": str(uuid4()), "kind": "evaluator", "attempt": 1, "job_id": job["id"]}
                malformed = valid | {"id": str(uuid4()), "attempt": None}
                usage = {"call_id": "paid", "provider": "openai", "model": "gpt-4.1",
                         "input_tokens": 250000, "output_tokens": 100000}
                self.store.record_judge_usage(UUID(valid["id"]), 1, [usage])
                if with_verdict:
                    rows = [row for row in self.kitaru.evaluations.values() if row["experiment_run_id"] == run_id]
                    rows[0]["task_id"], rows[1]["task_id"] = valid["id"], malformed["id"]
                    self.store.record_judge_usage(UUID(malformed["id"]), 1, [usage])
                self.kitaru.answer_once("GET", "/api/v1/tasks", httpx.Response(200, json={"items": [malformed, valid]}))

                detail = self.status(loop_id)
                self.assertEqual(detail["outcome"], "budget_reached")
                self.assertEqual(detail["runs"]["used"], 1)
                result = detail["experiments"][0]["runs"][0]["result"]
                self.assertTrue(result["cost_incomplete"])
                self.assertEqual(Decimal(result["judge_recorded_usd"]), Decimal("1.30"))
                if with_verdict:
                    self.assertEqual(Decimal(result["judge_estimate_usd"]), Decimal("0.03"))

    def test_a_temporary_task_lookup_failure_retries_collection_before_another_run_can_start(self):
        for with_verdict in (True, False):
            with self.subTest(with_verdict=with_verdict):
                loop_id = self.started(key=str(with_verdict), name=f"Retry {with_verdict}", n=2, k=1,
                                       budget_usd="0.30", control_estimate_usd="0.10")
                run_id = self.latest_run()
                self.kitaru.finish(run_id, cost="0.005", results={(0, "policy"): [False] if with_verdict else []})
                job = next(job for job in self.kitaru.jobs.values() if job["experiment_run_id"] == run_id)
                task = next(task for task in self.kitaru.tasks.values()
                            if task["job_id"] == job["id"] and task["kind"] == "evaluator")
                task_id = uuid4()
                self.kitaru.tasks[str(task_id)] = task | {"id": str(task_id)}
                if with_verdict:
                    verdict = next(row for row in self.kitaru.evaluations.values() if row["experiment_run_id"] == run_id)
                    verdict["task_id"] = str(task_id)
                self.store.record_judge_usage(task_id, 1, [{
                    "call_id": "paid", "provider": "openai", "model": "gpt-4.1",
                    "input_tokens": 250000, "output_tokens": 100000,
                }])
                self.kitaru.fail("GET", "/api/v1/tasks", 503)
                self.assertEqual(self.api.get(f"{LOOPS}/{loop_id}", headers=OWNER).status_code, 503)
                self.assertEqual(self.outcomes(loop_id), [[None]])
                detail = self.status(loop_id)
                self.assertEqual(detail["outcome"], "budget_reached")
                self.assertEqual(detail["runs"]["used"], 1)
                self.assertEqual(Decimal(detail["spend"]["judge_recorded_usd"]), Decimal("1.30"))

    def test_refused_evaluator_task_history_keeps_the_conservative_run_charge(self):
        loop_id = self.started(n=1, k=1)
        self.kitaru.finish(self.latest_run(), cost="0.01", results={(0, "policy"): []})
        self.kitaru.fail("GET", "/api/v1/tasks", 422)
        detail = self.status(loop_id)
        result = detail["experiments"][0]["runs"][0]["result"]
        self.assertEqual(result["outcome"], "incomplete")
        self.assertTrue(result["cost_incomplete"])
        self.assertEqual(Decimal(detail["spend"]["accounted_usd"]), Decimal("0.10"))

    def test_unknown_judge_warns_at_start_and_after_collection(self):
        warning = ("Judge cost is not included for evaluator policy@1: its model or price is unknown. "
                   "To include it, set `judge_models` or `judge_estimate_usd` when you start the next Loop.")
        reply = self.start({"judge_models": {"policy@1": "unknown-model"}})
        self.assertEqual(reply.status_code, 201, reply.text)
        self.assertIn(warning, reply.json()["warnings"])
        self.finish("pass", cost="0.02")
        detail = self.status(reply.json()["loop_id"])
        self.assertEqual(detail["warnings"].count(warning), 1)
        self.assertEqual(detail["spend"]["judge_cost_unknown"], ["policy@1"])
        result = detail["experiments"][0]["runs"][0]["result"]
        self.assertEqual(result["judge_cost_unknown"], ["policy@1"])

    def test_collect_adds_judge_estimates_to_accounted_spend(self):
        # policy@1 is a Judge; tone@1 has no provider and no model, so it is deterministic and costs $0.
        config = {"judge_models": {"policy@1": "gpt-4o"}}
        loop_id = self.started(**TWO_EVALUATORS, **config)
        run_id = self.latest_run()
        self.finish("pass", cost="0.02")
        detail = self.status(loop_id)
        result = self.stored(loop_id)["experiments"][0]["runs"][0]["result"]
        judge_estimate = Decimal(result["judge_estimate_usd"])
        self.assertGreater(judge_estimate, 0)
        policy_only = sum(judge_cost(session, {"ref": "policy@1", "provider": None}, None, config)
                          for session in self.kitaru.sessions.values() if session.get("experiment_run_id") == run_id)
        self.assertEqual(judge_estimate, policy_only)
        self.assertEqual(result["judge_cost_unknown"], [])
        self.assertEqual(Decimal(result["cost_usd"]), Decimal(result["recorded_cost_usd"]) + judge_estimate)
        self.assertEqual(Decimal(detail["spend"]["accounted_usd"]), Decimal(result["cost_usd"]))

    def test_collect_prices_judges_from_the_refreshed_catalog(self):
        loop_id = self.started(judge_models={"policy@1": REFRESHED_JUDGE})
        self.finish("pass", cost="0.02")
        with refreshed_catalog():
            detail = self.status(loop_id)
        result = self.stored(loop_id)["experiments"][0]["runs"][0]["result"]
        self.assertEqual(result["judge_cost_unknown"], [])
        self.assertGreater(Decimal(result["judge_estimate_usd"]), 0)
        self.assertEqual(detail["spend"]["judge_cost_unknown"], [])
        # Preflight could not price policy@1, but the collected Run could: no warning is left.
        self.assertFalse([warning for warning in detail["warnings"] if warning.startswith("Judge cost is not included")])

    def test_priced_reports_clear_a_judges_preflight_warning_even_without_verdicts(self):
        loop_id = self.started(n=1, k=1, judge_models={"policy@1": "unknown-model"})
        self.assertIn("policy@1", self.stored(loop_id)["preflight"]["judge_cost_unknown"])
        self.kitaru.finish(self.latest_run(), results={(0, "policy"): [], (1, "policy"): []})
        for old_id, task in list(self.kitaru.tasks.items()):
            if task["kind"] == "evaluator":
                task_id = uuid4()
                del self.kitaru.tasks[old_id]
                self.kitaru.tasks[str(task_id)] = task | {
                    "id": str(task_id), "plugin_version_id": self.kitaru.evaluator_versions[EVALUATOR_ID, 1]["id"],
                }
                self.store.record_judge_usage(task_id, 1, [{
                    "call_id": "priced", "provider": "openai", "model": "gpt-4.1",
                    "input_tokens": 25000, "output_tokens": 10000,
                }])
        detail = self.status(loop_id)
        self.assertEqual(detail["experiments"][0]["runs"][0]["result"]["outcome"], "incomplete")
        self.assertEqual(Decimal(detail["spend"]["judge_recorded_usd"]), Decimal("0.26"))
        self.assertEqual(detail["spend"]["judge_cost_unknown"], [])
        self.assertFalse(any(w.startswith("Judge cost is not included") for w in detail["warnings"]))

    def test_a_judge_that_wrote_no_result_keeps_its_preflight_warning(self):
        # Both Judges are unknown at Preflight. After the refresh, tone@1 is priced, but policy@1 failed before
        # writing a result: only policy@1 keeps its warning.
        judges = {"policy@1": REFRESHED_JUDGE, "tone@1": REFRESHED_JUDGE}
        loop_id = self.started(**TWO_EVALUATORS, judge_models=judges)
        self.kitaru.finish(self.latest_run(), "pass", results={(0, "policy"): [], (1, "policy"): []})
        with refreshed_catalog():
            detail = self.status(loop_id)
        warnings = [warning for warning in detail["warnings"] if warning.startswith("Judge cost is not included")]
        self.assertEqual(len(warnings), 1)
        self.assertIn("policy@1", warnings[0])

    def test_a_typesafe_judge_keeps_the_jev_model_chosen_at_preflight(self):
        # policy@1 is a TypeSafe Judge with no model: Preflight picks the newest jev model and the Loop keeps it,
        # even after a refreshed catalog lists a newer one.
        self.kitaru.evaluators[EVALUATOR_ID]["provider"] = "typesafe"
        loop_id = self.started()
        self.assertEqual(self.stored(loop_id)["preflight"]["judge_default_models"], {"policy@1": "jev-1.14.0"})
        run_id = self.latest_run()
        self.finish("pass", cost="0.02")
        with refreshed_catalog():
            self.status(loop_id)
        result = self.stored(loop_id)["experiments"][0]["runs"][0]["result"]
        evaluator = {"ref": "policy@1", "provider": "typesafe"}
        at_preflight = sum(judge_cost(session, evaluator, None, {})
                           for session in self.kitaru.sessions.values() if session.get("experiment_run_id") == run_id)
        self.assertEqual(Decimal(result["judge_estimate_usd"]), at_preflight)

    def set_model_calls(self, *calls):
        session_ids = [session_id for session_id, session in self.kitaru.sessions.items()
                       if session.get("experiment_run_id") == self.latest_run()]
        priced, unpriced = session_ids
        self.kitaru.sessions[unpriced].update(cost=None, llm_call_count=len(calls))
        self.kitaru.session_nodes[unpriced] = list(calls)
        return priced, unpriced

    def test_collect_accounts_the_filled_cost_and_skips_sessions_with_a_total(self):
        loop_id = self.started()
        self.finish("pass", cost="0.02")
        priced, unpriced = self.set_model_calls({
            "node_type": "llm_call", "model": "gpt-4o", "model_provider": "openai",
            "tokens": {"input_tokens": 1_000, "output_tokens": 100},
        })

        detail = self.status(loop_id)
        result = self.stored(loop_id)["experiments"][0]["runs"][0]["result"]
        self.assertFalse(result["cost_incomplete"])
        self.assertEqual(Decimal(result["kitaru_cost_usd"]), Decimal("0.02"))
        repriced = Decimal(result["repriced_cost_usd"])
        self.assertGreater(repriced, 0)
        self.assertNotIn("cost_usd", result)
        cost = detail["experiments"][0]["runs"][0]["result"]["cost_usd"]
        self.assertEqual(Decimal(cost), Decimal("0.02") + repriced)
        self.assertEqual(detail["spend"]["repriced_usd"], result["repriced_cost_usd"])
        self.assertEqual(detail["spend"]["accounted_usd"], cost)
        self.assertLess(Decimal(detail["spend"]["accounted_usd"]), Decimal("0.10"))
        reads = [request.url.path for request in self.kitaru.requests if "filter" in request.url.params]
        self.assertIn(f"/api/v1/sessions/{unpriced}/nodes", reads)
        self.assertNotIn(f"/api/v1/sessions/{priced}/nodes", reads)

    def test_collect_keeps_known_spend_on_a_scored_run_with_an_unpriced_model_call(self):
        loop_id = self.started()
        self.finish("pass", cost="0.02")
        model_call = {"node_type": "llm_call", "model": "gpt-4o", "model_provider": "openai",
                      "tokens": {"input_tokens": 1_000, "output_tokens": 100}}
        self.set_model_calls(model_call | {"cost": "0.15"}, model_call, model_call | {"model": "unknown-model"})

        detail = self.status(loop_id)
        result = self.stored(loop_id)["experiments"][0]["runs"][0]["result"]
        self.assertEqual((result["outcome"], result["cost_incomplete"]), ("complete", True))
        self.assertEqual(result["kitaru_cost_usd"], "0.17")
        self.assertGreater(Decimal(result["repriced_cost_usd"]), 0)
        self.assertEqual(Decimal(result["recorded_cost_usd"]), Decimal("0.17") + Decimal(result["repriced_cost_usd"]))
        self.assertEqual(detail["spend"]["accounted_usd"], result["recorded_cost_usd"])
        self.assertEqual(detail["status"], "running")
        session = next(row for row in detail["experiments"][0]["sessions"] if row["session_id"] == "recorded-2")
        self.assertEqual((session["cost_usd"], session["cost_runs"]), ("0", 0))

    def test_a_recovered_session_cost_appears_in_run_evidence_and_experiment_totals(self):
        loop_id = self.started()
        self.finish("pass", cost="0.02")
        _, unpriced = self.set_model_calls(
            {"node_type": "llm_call", "cost": "0.01"},
            {"node_type": "llm_call", "model": "gpt-4o", "model_provider": "openai",
             "tokens": {"input_tokens": 1_000, "output_tokens": 100}},
        )

        detail = self.status(loop_id)
        recovered = Decimal("0.01") + Decimal(detail["spend"]["repriced_usd"])
        run = self.api.get(f"{LOOPS}/{loop_id}/experiments/0/runs/1", headers=OWNER)
        self.assertEqual(run.status_code, 200, run.text)
        run_detail = run.json()
        evidence = next(row for row in run_detail["evidence"] if row["result_session_id"] == unpriced)
        self.assertEqual(Decimal(evidence["cost_usd"]), recovered)
        baseline_id = evidence["baseline_session_id"]
        session = next(row for row in run_detail["result"]["sessions"] if row["session_id"] == baseline_id)
        self.assertEqual(Decimal(session["cost_usd"]), recovered)
        session_report = next(row for row in detail["experiments"][0]["sessions"] if row["session_id"] == baseline_id)
        self.assertEqual((Decimal(session_report["cost_usd"]), session_report["cost_runs"]), (recovered, 1))

    def test_a_rejected_pricing_read_keeps_the_score_and_other_known_spend(self):
        loop_id = self.started()
        self.finish("pass", cost="0.02")
        _, unpriced = self.set_model_calls({"node_type": "llm_call", "cost": "0.01"})
        self.kitaru.fail("GET", f"/api/v1/sessions/{unpriced}/nodes", 422)

        detail = self.status(loop_id)
        result = self.stored(loop_id)["experiments"][0]["runs"][0]["result"]
        self.assertEqual((result["outcome"], result["cost_incomplete"]), ("complete", True))
        self.assertEqual(detail["spend"]["recorded_usd"], "0.02")
        self.assertEqual(detail["spend"]["accounted_usd"], "0.10")
        self.assertEqual(detail["status"], "running")

    def test_a_transient_model_call_read_failure_leaves_the_run_for_collection_to_retry(self):
        loop_id = self.started()
        self.finish("pass", cost="0.02")
        _, unpriced = self.set_model_calls({"node_type": "llm_call", "cost": "0.01"})
        self.kitaru.fail("GET", f"/api/v1/sessions/{unpriced}/nodes", 503)

        self.assertEqual(self.api.get(f"{LOOPS}/{loop_id}", headers=OWNER).status_code, 503)
        self.assertEqual(self.outcomes(loop_id), [[None]])
        detail = self.status(loop_id)
        self.assertEqual(detail["spend"]["accounted_usd"], "0.03")


class KeyAndOwnerTest(StepsTest):
    def test_every_kitaru_request_uses_the_callers_key_and_the_key_is_never_kept(self):
        with self.assertLogs(level=logging.DEBUG) as logs:
            logging.getLogger("evalve_backend").debug("Capture every evalve_backend log line.")
            loop_id = self.started()
            self.kitaru.fail("GET", r"/api/v1/experiment-runs/[^/]+", 500)
            self.assertEqual(self.api.get(f"{LOOPS}/{loop_id}", headers=OWNER).status_code, 503)
            self.finish("fail")
            self.status(loop_id)
            self.propose(loop_id)
            self.api.post(f"{LOOPS}/{loop_id}/cancel", headers=OWNER)
        self.assertEqual({r.headers["authorization"] for r in self.kitaru.requests}, {OWNER["Authorization"]})
        self.assertNotIn(TOKEN, "\n".join(logs.output))
        self.assertNotIn(TOKEN, json.dumps(self.store._loops, default=str))

    def test_two_status_calls_at_the_same_time_start_one_run(self):
        loop_id = self.started()
        self.finish("pass")
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(lambda _: self.api.get(f"{LOOPS}/{loop_id}", headers=OWNER), range(2)))
        self.assertEqual({reply.status_code for reply in replies}, {200})
        self.assertEqual(len(self.kitaru.runs), 2)
        self.assertEqual(len(self.stored(loop_id)["experiments"][0]["runs"]), 2)

    def test_a_status_call_while_another_call_holds_the_lock_changes_nothing(self):
        loop_id = self.started()
        self.finish("pass")
        lock = self.store.lock_loop(loop_id)
        self.assertEqual(self.status(loop_id)["next"]["action"], "collect")
        self.assertEqual(self.outcomes(loop_id), [[None]])
        lock.release()
        self.status(loop_id)
        self.assertEqual(self.outcomes(loop_id), [["complete", None]])

    def test_a_teammate_status_call_moves_nothing(self):
        loop_id = self.started()
        self.finish("pass")
        self.kitaru.requests.clear()
        detail = self.status(loop_id, TEAMMATE)
        self.assertEqual((detail["status"], self.outcomes(loop_id)), ("running", [[None]]))
        self.assertEqual([r.url.path for r in self.kitaru.requests], ["/api/v1/accounts/me"])

    def test_a_teammate_status_call_does_not_apply_the_idle_limit(self):
        loop_id = self.waiting_for_a_change()
        self.store._loops[loop_id]["waiting_since"] -= timedelta(hours=30)
        self.assertEqual(self.status(loop_id, TEAMMATE)["status"], "running")
        self.assertEqual(self.end(loop_id), ("running", None))


if __name__ == "__main__":
    unittest.main()
