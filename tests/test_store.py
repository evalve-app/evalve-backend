"""Store contract tests and PostgreSQL migration and concurrency checks."""

import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.errors import CheckViolation
from psycopg.types.json import Jsonb
from pydantic import create_model

from evalve_backend import database, loop_rules, migrations, store
from evalve_backend.__main__ import main
from evalve_backend.loop_models import ReplayEvidence
from evalve_backend.store import (
    CATALOG_ATTEMPT_RETENTION, LoopStart, PollResult, PostgresStore, ReplayKey, RunPlan, RunWorker, StartResult,
)
from evalve_backend.task_sizing import TaskSize, read_task_size
from helpers import create_database, settings
from memory_store import MemoryStore

OWNER = "account-1"
STARTED = datetime(2026, 11, 17, 20, tzinfo=timezone.utc)
COLLECTED = STARTED + timedelta(minutes=2)
PLAN = RunPlan(Decimal("0.03125"), "cohort-v1", "agent-v1", STARTED)
START = LoopStart(
    OWNER, "Triage", "triage", "agent-1",
    # One Run is the whole Control Experiment, so one collected Run decides what the Loop does next.
    {"n": 1, "k": 1, "max_experiments": 10, "budget_usd": "1.00", "target": "1.0"},
    {"agent_version_id": PLAN.agent_version_id, "control_estimate_usd": "0.03125", "members": {"case-1": "Case 1"},
     "evaluator_specs": [{"evaluator": "policy", "version": 1, "version_id": "policy-v1", "params": {}}]},
    "start-1", "request-hash",
)
FAILED = {
    "run_id": "kitaru-run-1", "outcome": "complete", "recorded_cost_usd": "0.02",
    "cost_incomplete": False, "rows": [{"case": "case-1", "passed": False}],
    "verdicts": {"case-1": {"policy@1": False}},
}
PASSED = {**FAILED, "rows": [{"case": "case-1", "passed": True}], "verdicts": {"case-1": {"policy@1": True}}}
# This is what `loop_rules.provisional_sessions` gives for a Run in which one session is scored.
PROVISIONAL = [{"session_id": "case-1", "result": "pass",
                "evaluations": {"policy@1": {"passed": True, "n_a": False, "counts": True}}}]
SECRET_HASH = "a" * 64
POLLED = COLLECTED + timedelta(minutes=1)
DEADLINE = STARTED + timedelta(hours=1)
# The third job has no token, so it is not an Assignment.
WORKERS = [("job-1", "worker-1", "token-1"), ("job-2", "worker-2", "token-2"), ("job-3", "worker-3", None)]
ASSIGNMENTS = (
    {"run_id": "kitaru-run-1", "job_id": "job-1", "worker_id": "worker-1", "worker_token": "token-1"},
    {"run_id": "kitaru-run-1", "job_id": "job-2", "worker_id": "worker-2", "worker_token": "token-2"},
)
OPENED = {"state": "opened", "branch": "evalve-loop-1", "commit": "a" * 40,
          "url": "https://github.com/acme/agent/pull/7"}
NOT_CREATED = {"state": "not_created", "reason": "The Winner has no prompt change."}
PR_FAILED = {"state": "failed", "reason": "The push was refused."}


def race(*actions):
    ready = Barrier(len(actions), timeout=10)

    def run(action):
        ready.wait()
        return action()

    with ThreadPoolExecutor(max_workers=len(actions)) as pool:
        return list(pool.map(run, actions))


class StoreContract:
    def test_concurrent_usage_retries_preserve_the_first_report(self):
        task_id = uuid4()
        first = {"call_id": "call-1", "provider": "openai", "model": "gpt-4.1", "input_tokens": 20,
                 "cached_input_tokens": 2, "output_tokens": 5, "started_at": STARTED.isoformat()}
        calls = [first, first | {"call_id": "call-2"}]

        def report():
            return self.store.record_judge_usage(task_id, 1, calls)

        self.assertCountEqual(race(report, report), ["saved", "replayed"])
        self.assertEqual(self.store.record_judge_usage(task_id, 1, [first]), "conflict")
        self.assertEqual(self.store.record_judge_usage(task_id, 1, [first | {"output_tokens": 6}]), "conflict")
        self.assertEqual(report(), "replayed")
        self.assertEqual(self.store.record_judge_usage(task_id, 2, [first]), "saved")
        self.assertEqual(self.store.record_judge_usage(uuid4(), 1, [first]), "saved")
        self.assertEqual(self.store.judge_usage_for_tasks({task_id, uuid4()}),
                         {(str(task_id), 1): calls, (str(task_id), 2): [first]})

    def test_undated_calls_keep_the_first_attempt_receipt_on_retry(self):
        task = uuid4()
        calls = [{"call_id": "undated"}, {"call_id": "dated", "started_at": STARTED.isoformat()}]
        self.assertEqual(self.store.record_judge_usage(task, 1, calls), "saved")
        first = self.store.judge_usage_for_tasks({task})[str(task), 1]
        self.assertIsNotNone(datetime.fromisoformat(first[0]["started_at"]).utcoffset())
        self.assertEqual(first[1], calls[1])
        self.assertEqual(self.store.record_judge_usage(task, 1, calls), "replayed")
        self.assertEqual(self.store.judge_usage_for_tasks({task})[str(task), 1], first)

    def test_a_catalog_attempt_preserves_the_original_order_and_receipt_on_retry(self):
        version, older, newer, other = (uuid4() for _ in range(4))
        start = self.store.begin_model_catalog_attempt(version, older, OWNER, "spec", {}, STARTED)
        second = self.store.begin_model_catalog_attempt(version, newer, OWNER, "spec", {}, COLLECTED)
        self.assertLess(start["number"], second["number"])
        self.assertEqual(self.store.begin_model_catalog_attempt(version, older, OWNER, "retry", {}, COLLECTED),
                         start)
        self.assertIsNone(self.store.get_model_catalog(version))
        self.assertEqual(self.store.publish_model_catalog(other, newer, second["number"], {"models": []}, "new",
                                                          COLLECTED), "missing")

        result = {"models": [{"id": "gpt-4.1"}]}
        self.assertEqual(self.store.publish_model_catalog(version, newer, second["number"], result, "new",
                                                          COLLECTED), "saved")
        self.assertEqual(self.store.publish_model_catalog(version, older, start["number"], {"models": []}, "older",
                                                          COLLECTED), "superseded")
        self.assertEqual(self.store.publish_model_catalog(version, newer, second["number"], result, "new",
                                                          COLLECTED), "replayed")
        self.assertEqual(self.store.publish_model_catalog(version, newer, second["number"], {"models": []}, "changed",
                                                          COLLECTED), "conflict")
        stored = self.store.get_model_catalog(version)
        self.assertEqual((stored["started_at"], stored["result"]), (COLLECTED, result))
        self.assertIsNone(self.store.get_model_catalog(other))

    def test_concurrent_catalog_publications_always_leave_the_newest_attempt_current(self):
        version, older, newer = uuid4(), uuid4(), uuid4()
        first = self.store.begin_model_catalog_attempt(version, older, OWNER, "spec", {}, STARTED)
        second = self.store.begin_model_catalog_attempt(version, newer, OWNER, "spec", {}, COLLECTED)
        old, new = race(
            lambda: self.store.publish_model_catalog(
                version, older, first["number"], {"models": [{"id": "old"}]}, "older", COLLECTED,
            ),
            lambda: self.store.publish_model_catalog(
                version, newer, second["number"], {"models": [{"id": "new"}]}, "newer", COLLECTED,
            ),
        )
        self.assertIn(old, ("saved", "superseded"))
        self.assertEqual(new, "saved")
        self.assertEqual(self.store.get_model_catalog(version)["result"], {"models": [{"id": "new"}]})

    def test_expired_catalog_attempts_are_pruned_across_versions_and_current_receipts_survive(self):
        version, other_version, abandoned_id, superseded_id, current_id = (uuid4() for _ in range(5))
        abandoned = self.store.begin_model_catalog_attempt(other_version, abandoned_id, OWNER, "spec", {}, STARTED)
        older = self.store.begin_model_catalog_attempt(version, superseded_id, OWNER, "spec", {}, STARTED)
        current = self.store.begin_model_catalog_attempt(version, current_id, OWNER, "spec", {}, COLLECTED)
        result = {"models": []}
        self.assertEqual(self.store.publish_model_catalog(version, superseded_id, older["number"], result, "old",
                                                          STARTED), "saved")
        self.assertEqual(self.store.publish_model_catalog(version, current_id, current["number"], result, "current",
                                                          COLLECTED), "saved")
        now = COLLECTED + CATALOG_ATTEMPT_RETENTION
        self.assertEqual(self.store.publish_model_catalog(other_version, abandoned_id, abandoned["number"], result,
                                                          "late", now), "missing")
        self.store.begin_model_catalog_attempt(uuid4(), uuid4(), OWNER, "spec", {}, now)
        self.assertIsNone(self.store.get_model_catalog_attempt(other_version, abandoned_id))
        self.assertIsNone(self.store.get_model_catalog_attempt(version, superseded_id))
        self.assertEqual(self.store.get_model_catalog(version)["result"], result)
        self.assertEqual(self.store.publish_model_catalog(version, current_id, current["number"], result, "current",
                                                          now), "replayed")

    def start(self):
        created = self.store.start_loop(START, PLAN)
        self.assertEqual(created.disposition, "created")
        return created.loop_id

    def collect_control(self, loop_id, result=FAILED, *, needs_change=True):
        self.assertTrue(self.store.record_experiment_id(OWNER, loop_id, 0, "kitaru-experiment-0"))
        self.assertFalse(self.store.record_experiment_id(OWNER, loop_id, 0, "different-experiment"))
        self.assertTrue(self.store.record_run_id(OWNER, loop_id, 0, 1, "kitaru-run-1"))
        self.assertTrue(self.store.record_run_id(OWNER, loop_id, 0, 1, "kitaru-run-1"))
        self.assertFalse(self.store.record_run_id(OWNER, loop_id, 0, 1, "different-run"))
        wrong_run = {**result, "run_id": "other-run"}
        self.assertFalse(self.store.collect_run(OWNER, loop_id, 0, 1, wrong_run, COLLECTED, needs_change=needs_change))
        self.assertTrue(self.store.collect_run(OWNER, loop_id, 0, 1, result, COLLECTED, needs_change=needs_change))

    def test_replay_chunks_follow_control_results_and_support_unaligned_character_offsets(self):
        loop_id = self.start()
        self.collect_control(loop_id, needs_change=False)
        key = ReplayKey(loop_id, 0, 1, "replay-1")
        text = "🙂é" * 4099
        self.assertIsNone(self.store.get_replay_chunk(key, 4000))
        self.store.save_replay_chunks(key, 1, "first", text)
        for offset in (0, 3901, 4000, 7900, len(text), len(text) + 10000):
            self.assertEqual(self.store.get_replay_chunk(key, offset), {
                "revision": "first", "total_characters": len(text), "text": text[offset:offset + 4000],
            })

        self.assertTrue(self.store.add_run(OWNER, loop_id, 0, 2, PLAN))
        self.assertTrue(self.store.record_run_id(OWNER, loop_id, 0, 2, "kitaru-run-2"))
        self.assertTrue(self.store.collect_run(OWNER, loop_id, 0, 2, FAILED | {"run_id": "kitaru-run-2"},
                                               COLLECTED, needs_change=True))
        self.assertIsNone(self.store.get_replay_chunk(key, 4000))
        updated = text[:5000]
        self.store.save_replay_chunks(key, 2, "updated", updated)
        self.store.save_replay_chunks(key, 1, "first", text)
        self.assertEqual(self.store.get_replay_chunk(key, 4500), {
            "revision": "updated", "total_characters": 5000, "text": updated[4500:],
        })
        self.assertEqual(self.store.get_replay_chunk(key, 8000)["text"], "")

    def test_a_new_poll_invalidates_an_older_stopped_task_observation(self):
        loop_id = self.start()
        self.store.add_loop_task(OWNER, loop_id, SECRET_HASH)
        self.poll(loop_id)
        self.assertFalse(self.store.observe_loop_task(loop_id, 1, None, "failed_start", "old observation"))
        self.assertEqual(self.store.latest_loop_task(loop_id)["state"], "alive")
        details = {"stopCode": "EssentialContainerExited", "containers": [{"exitCode": 2}]}
        self.assertTrue(self.store.observe_loop_task(loop_id, 1, POLLED, "stopped", "task stopped", details=details))
        self.assertEqual(self.store.list_loop_tasks(loop_id)[0]["failure_details"], details)
        self.assertTrue(self.store.accepts_loop_task(loop_id, SECRET_HASH))
        self.assertEqual(self.poll(loop_id), PollResult())
        self.assertTrue(self.store.end_loop_task(loop_id, 1, "stopped", "task stopped"))
        self.assertFalse(self.store.accepts_loop_task(loop_id, SECRET_HASH))

    def test_an_interruption_cause_is_saved_before_reconciling_a_lost_submit_reply(self):
        loop_id = self.start()
        self.assertFalse(self.store.record_run_interruption(OWNER, loop_id, 0, 1, "not sent"))
        self.assertTrue(self.store.record_start_sent(OWNER, loop_id, 0, 1, STARTED))
        self.assertTrue(self.store.record_run_interruption(OWNER, loop_id, 0, 1, "contract refused"))
        self.assertEqual(self.store.get_run(OWNER, loop_id, 0, 1)["interruption_reason"], "contract refused")

    def test_an_interruption_cause_is_durable_and_first_writer_wins(self):
        loop_id = self.start()
        self.store.record_run_id(OWNER, loop_id, 0, 1, "kitaru-run-1")
        self.assertTrue(self.store.record_run_interruption(OWNER, loop_id, 0, 1, "three tasks stopped"))
        self.assertTrue(self.store.record_run_interruption(OWNER, loop_id, 0, 1, "different reason"))
        self.assertFalse(self.store.record_run_interruption("other", loop_id, 0, 1, "other owner"))
        self.assertEqual(self.store.get_run(OWNER, loop_id, 0, 1)["interruption_reason"], "three tasks stopped")

    def test_a_run_pins_its_initial_task_once_even_when_the_task_is_reused(self):
        loop_id = self.start()
        self.store.add_loop_task(OWNER, loop_id, SECRET_HASH)
        self.assertTrue(self.store.record_run_task_attempt(OWNER, loop_id, 0, 1, 1))
        self.store.add_loop_task(OWNER, loop_id, "b" * 64)
        self.assertTrue(self.store.record_run_task_attempt(OWNER, loop_id, 0, 1, 1))
        self.assertFalse(self.store.record_run_task_attempt(OWNER, loop_id, 0, 1, 2))
        self.assertFalse(self.store.record_run_task_attempt("other", loop_id, 0, 1, 1))
        self.assertEqual(self.store.get_run(OWNER, loop_id, 0, 1)["loop_task_start_attempt"], 1)
        self.assertEqual(self.store.get_loop(OWNER, loop_id)["experiments"][0]["runs"][0]["loop_task_start_attempt"], 1)

    def test_the_collect_that_ends_the_control_experiment_removes_the_evaluators_that_apply_to_no_session(self):
        policy = {"evaluator": "policy", "version": 1, "version_id": "policy-v1", "params": {}}
        tone = {"evaluator": "tone", "version": 2, "version_id": "tone-v2", "params": {"strict": True}}
        start = replace(
            START,
            config=START.config | {"evaluators": [{"ref": "tone@2", "params": {"strict": True}}, {"ref": "policy@1"}]},
            preflight=START.preflight | {"evaluators": ["tone@2", "policy@1"], "evaluator_specs": [tone, policy]},
        )
        loop_id = self.store.start_loop(start, PLAN).loop_id
        self.assertTrue(self.store.record_run_id(OWNER, loop_id, 0, 1, "kitaru-run-1"))
        removed = [{"evaluator": "tone@2", "reason": "It applies to no session."}]
        self.assertFalse(self.store.collect_run(OWNER, loop_id, 0, 1, FAILED | {"run_id": "other-run"}, COLLECTED,
                                                needs_change=True, unused_evaluators=removed, remove_unused=True))
        self.assertEqual(self.store.get_loop(OWNER, loop_id)["preflight"], start.preflight)

        self.assertTrue(self.store.collect_run(OWNER, loop_id, 0, 1, FAILED, COLLECTED, needs_change=True,
                                               unused_evaluators=removed, remove_unused=True))
        loop = self.store.get_loop(OWNER, loop_id)
        self.assertEqual(loop["config"]["evaluators"], [{"ref": "policy@1"}])
        self.assertEqual(loop["preflight"], start.preflight | {
            "evaluators": ["policy@1"], "evaluator_specs": [policy], "removed_evaluators": removed,
        })
        self.assertEqual(loop["waiting_since"], COLLECTED)

    def two_evaluator_start(self) -> tuple[LoopStart, str]:
        policy = {"evaluator": "policy", "version": 1, "version_id": "policy-v1", "params": {}}
        tone = {"evaluator": "tone", "version": 2, "version_id": "tone-v2", "params": {"strict": True}}
        start = replace(
            START,
            config=START.config | {"evaluators": [{"ref": "tone@2", "params": {"strict": True}}, {"ref": "policy@1"}]},
            preflight=START.preflight | {"evaluators": ["tone@2", "policy@1"], "evaluator_specs": [tone, policy]},
        )
        return start, self.store.start_loop(start, PLAN).loop_id

    def test_a_collect_records_the_evaluators_that_apply_to_no_session_and_keeps_the_settings(self):
        start, loop_id = self.two_evaluator_start()
        self.assertTrue(self.store.record_run_id(OWNER, loop_id, 0, 1, "kitaru-run-1"))
        unused = [{"evaluator": "tone@2", "reason": "It applies to no session."}]
        self.assertTrue(self.store.collect_run(OWNER, loop_id, 0, 1, FAILED, COLLECTED, needs_change=False,
                                               unused_evaluators=unused))
        loop = self.store.get_loop(OWNER, loop_id)
        self.assertEqual(loop["config"]["evaluators"], start.config["evaluators"])
        self.assertEqual(loop["preflight"], start.preflight | {"removed_evaluators": unused})
        # The end of the Loop keeps the record.
        self.assertTrue(self.store.transition(OWNER, loop_id, ("running",), "completed", "already_passing"))
        self.assertEqual(self.store.get_loop(OWNER, loop_id)["preflight"]["removed_evaluators"], unused)

    def test_a_collect_with_no_unused_evaluator_keeps_an_earlier_record(self):
        start, loop_id = self.two_evaluator_start()
        unused = [{"evaluator": "tone@2", "reason": "It applies to no session."}]
        self.assertTrue(self.store.record_run_id(OWNER, loop_id, 0, 1, "kitaru-run-1"))
        self.assertTrue(self.store.collect_run(OWNER, loop_id, 0, 1, FAILED, COLLECTED, needs_change=False,
                                               unused_evaluators=unused))
        self.assertTrue(self.store.add_run(OWNER, loop_id, 0, 2, PLAN))
        self.assertTrue(self.store.record_run_id(OWNER, loop_id, 0, 2, "kitaru-run-2"))
        self.assertTrue(self.store.collect_run(OWNER, loop_id, 0, 2, FAILED | {"run_id": "kitaru-run-2"}, COLLECTED,
                                               needs_change=False))
        self.assertEqual(self.store.get_loop(OWNER, loop_id)["preflight"]["removed_evaluators"], unused)

    def test_store_checkpoints_are_readable_by_loop_rules(self):
        loop_id = self.start()
        loop = self.store.get_loop(OWNER, loop_id)
        self.assertEqual((loop["status"], loop["outcome"], loop["config"], loop["preflight"]),
                         ("running", None, START.config, START.preflight))
        self.assertEqual(loop["experiments"][0]["name"], f"evalve-{loop_id}-exp-0")
        run = self.store.get_run(OWNER, loop_id, 0, 1)
        self.assertIsNone(run["run_id"])
        self.assertEqual((run["cohort_version_id"], run["agent_version_id"], run["submit_started_at"],
                          run["estimated_cost_usd"]),
                         (PLAN.cohort_version_id, PLAN.agent_version_id, STARTED, PLAN.estimated_cost_usd))
        self.assertEqual(loop_rules.decide(loop["config"], loop)["action"], "resume_start")
        self.assertFalse(self.store.add_experiment(OWNER, loop_id, 1, {}, "Too early", PLAN))

        self.collect_control(loop_id)
        loop = self.store.get_loop(OWNER, loop_id)
        self.assertEqual(loop["experiments"][0]["experiment_id"], "kitaru-experiment-0")
        self.assertEqual(loop["waiting_since"], COLLECTED)
        self.assertEqual(loop_rules.decide(loop["config"], loop, COLLECTED, loop["waiting_since"])["action"],
                         "needs_change")
        run = self.store.get_run(OWNER, loop_id, 0, 1)
        self.assertEqual(run["evidence"], FAILED["rows"])
        self.assertEqual(run["collected_at"], COLLECTED)
        self.assertFalse(self.store.collect_run(OWNER, loop_id, 0, 1, PASSED, COLLECTED + timedelta(hours=1),
                                               needs_change=False))
        self.assertEqual(self.store.get_loop(OWNER, loop_id)["waiting_since"], COLLECTED)

        edit = {"system_prompt": "Ask one question."}
        override = edit | {"model": "control-model"}
        self.assertFalse(self.store.add_experiment(OWNER, loop_id, 2, override, "Wrong number", PLAN))
        self.assertTrue(self.store.add_experiment(
            OWNER, loop_id, 1, override, "One question", PLAN, base_experiment=0, base_rationale="Preserves the Control prompt.",
            proposed_edit=edit, proposed_estimate_usd=Decimal("0.03"),
        ))
        self.assertFalse(self.store.add_experiment(OWNER, loop_id, 1, override, "Repeated", PLAN))
        loop = self.store.get_loop(OWNER, loop_id)
        self.assertIsNone(loop["waiting_since"])
        self.assertEqual([(item["number"], item["override"]) for item in loop["experiments"]],
                         [(0, {}), (1, override)])
        self.assertIsNone(loop["experiments"][0]["base_experiment"])
        self.assertEqual(loop["experiments"][1]["base_experiment"], 0)
        self.assertEqual(loop["experiments"][1]["base_rationale"], "Preserves the Control prompt.")
        self.assertEqual(loop["experiments"][1]["proposed_edit"], edit)
        self.assertEqual(loop["experiments"][1]["proposed_estimate_usd"], Decimal("0.03"))
        self.assertEqual(loop["experiments"][1]["runs"][0]["number"], 1)
        self.assertEqual(loop_rules.decide(loop["config"], loop)["action"], "resume_start")

    def test_save_a_second_run_in_order(self):
        loop_id = self.start()
        self.assertFalse(self.store.add_run(OWNER, loop_id, 0, 2, PLAN))
        self.collect_control(loop_id, PASSED, needs_change=False)
        self.assertFalse(self.store.add_run(OWNER, loop_id, 0, 3, PLAN))
        self.assertTrue(self.store.add_run(OWNER, loop_id, 0, 2, replace(PLAN, submit_started_at=COLLECTED)))
        loop = self.store.get_loop(OWNER, loop_id)
        self.assertEqual([run["number"] for run in loop["experiments"][0]["runs"]], [1, 2])
        self.assertEqual(loop_rules.decide(loop["config"], loop)["action"], "resume_start")

    def test_start_idempotency_and_active_slug(self):
        self.assertIsNone(self.store.find_start(OWNER, START.idempotency_key, START.request_hash))
        loop_id = self.start()
        self.assertEqual(self.store.find_start(OWNER, START.idempotency_key, START.request_hash),
                         StartResult("replayed", loop_id))
        self.assertEqual(self.store.start_loop(START, PLAN), StartResult("replayed", loop_id))
        self.assertEqual(self.store.start_loop(replace(START, request_hash="changed"), PLAN),
                         StartResult("key_conflict"))
        next_start = replace(START, idempotency_key="start-2")
        self.assertEqual(self.store.start_loop(next_start, PLAN), StartResult("slug_conflict"))
        self.assertTrue(self.store.transition(OWNER, loop_id, ("running",), "completed", "max_experiments"))
        self.assertEqual(self.store.start_loop(next_start, PLAN).disposition, "created")
        self.assertEqual(self.store.start_loop(START, PLAN), StartResult("replayed", loop_id))

    def test_reads_and_writes_scope_to_owner(self):
        loop_id = self.start()
        outsider = "account-2"
        other = self.store.start_loop(replace(START, owner_account_id=outsider, agent_id="different-agent"), PLAN)
        self.assertEqual(other.disposition, "created")
        self.assertIsNone(self.store.get_loop(outsider, loop_id))
        self.assertIsNone(self.store.get_run(outsider, loop_id, 0, 1))
        self.assertFalse(self.store.record_run_id(outsider, loop_id, 0, 1, "run"))
        self.assertFalse(self.store.transition(outsider, loop_id, ("running",), "failed", "error"))
        self.assertEqual([item["loop_id"] for item in self.store.list_loops(outsider)], [other.loop_id])
        self.assertEqual([item["loop_id"] for item in self.store.list_loops(OWNER, status="running")], [loop_id])
        self.assertEqual(self.store.list_loops(OWNER, status="completed"), [])
        self.assertEqual({item["loop_id"] for item in self.store.list_loops(None)}, {loop_id, other.loop_id})
        # The agent filter, alone and with the other filters.
        self.assertEqual([item["loop_id"] for item in self.store.list_loops(None, agent_id="different-agent")], [other.loop_id])
        self.assertEqual([item["loop_id"] for item in self.store.list_loops(None, agent_id=START.agent_id)], [loop_id])
        self.assertEqual(self.store.list_loops(OWNER, agent_id="different-agent"), [])
        self.assertEqual(self.store.list_loops(None, agent_id=START.agent_id, status="completed"), [])
        self.assertEqual(self.store.list_loops(None, agent_id="no-such-agent"), [])
        # A list item has the same form as one Loop, with its Experiments and Runs.
        self.assertEqual(self.store.list_loops(OWNER), [self.store.get_loop(OWNER, loop_id)])
        self.assertEqual(self.store.list_loops(outsider), [self.store.get_loop(outsider, other.loop_id)])
        self.assertEqual(self.store.get_loop(None, loop_id)["owner_account_id"], OWNER)
        self.assertEqual(self.store.get_run(None, loop_id, 0, 1), self.store.get_run(OWNER, loop_id, 0, 1))

    def test_idle_expiry_cannot_overwrite_a_committed_proposal(self):
        loop_id = self.start()
        self.collect_control(loop_id)
        self.assertFalse(self.store.expire_waiting_loop("account-2", loop_id, COLLECTED, "Expired"))
        self.assertTrue(self.store.add_experiment(OWNER, loop_id, 1, {"model": "new"}, "Try a model", PLAN,
                                                  control_model="resolved-control"))
        self.assertFalse(self.store.expire_waiting_loop(OWNER, loop_id, COLLECTED, "Expired"))
        loop = self.store.get_loop(None, loop_id)
        self.assertEqual(loop["status"], "running")
        self.assertEqual(loop["preflight"]["control_model"], "resolved-control")

    def passed(self, *, draft_pr=True, slug="triage") -> str:
        """A Loop that ended `passed`. The store does not check the Runs when a Loop ends."""
        start = replace(START, config=START.config | {"draft_pr": draft_pr}, slug=slug, idempotency_key=slug)
        loop_id = self.store.start_loop(start, PLAN).loop_id
        self.assertTrue(self.store.transition(OWNER, loop_id, ("running",), "completed", "passed"))
        return loop_id

    def test_a_draft_pr_record_is_stored_on_a_passed_loop_that_asked_for_a_draft_pr(self):
        loop_id = self.passed()
        self.assertIsNone(self.store.get_loop(OWNER, loop_id)["draft_pr"])
        before = self.store.get_loop(OWNER, loop_id)
        self.assertTrue(self.store.record_draft_pr(OWNER, loop_id, OPENED))
        after = self.store.get_loop(OWNER, loop_id)
        self.assertEqual(after["draft_pr"], OPENED)
        self.assertEqual((after["status"], after["outcome"]), ("completed", "passed"))
        self.assertGreaterEqual(after["updated_at"], before["updated_at"])
        self.assertEqual(self.store.list_loops(OWNER), [after])

    def test_a_draft_pr_record_is_refused_for_each_other_loop_and_for_a_different_account(self):
        running = self.start()
        self.assertFalse(self.store.record_draft_pr(OWNER, running, OPENED))
        self.assertTrue(self.store.transition(OWNER, running, ("running",), "completed", "max_experiments"))
        self.assertFalse(self.store.record_draft_pr(OWNER, running, OPENED))
        not_asked = self.passed(draft_pr=False, slug="not-asked")
        self.assertFalse(self.store.record_draft_pr(OWNER, not_asked, OPENED))
        asked = self.passed(slug="asked")
        self.assertFalse(self.store.record_draft_pr("account-2", asked, OPENED))
        for loop_id in (running, not_asked, asked):
            self.assertIsNone(self.store.get_loop(None, loop_id)["draft_pr"])

    def test_a_failed_draft_pr_record_is_replaced_and_a_final_record_is_kept(self):
        for final in (OPENED, NOT_CREATED):
            with self.subTest(final=final["state"]):
                loop_id = self.passed(slug=final["state"])
                self.assertTrue(self.store.record_draft_pr(OWNER, loop_id, PR_FAILED))
                self.assertTrue(self.store.record_draft_pr(OWNER, loop_id, PR_FAILED | {"reason": "No login."}))
                self.assertTrue(self.store.record_draft_pr(OWNER, loop_id, final))
                saved = self.store.get_loop(OWNER, loop_id)
                # The same record again is not a change.
                self.assertTrue(self.store.record_draft_pr(OWNER, loop_id, dict(reversed(final.items()))))
                self.assertEqual(self.store.get_loop(OWNER, loop_id), saved)
                for other in (PR_FAILED, OPENED | {"commit": "b" * 40}, NOT_CREATED | {"reason": "Different."}):
                    if other != final:
                        self.assertFalse(self.store.record_draft_pr(OWNER, loop_id, other))
                self.assertEqual(self.store.get_loop(OWNER, loop_id), saved)

    def test_two_different_final_draft_pr_records_at_the_same_time_store_one(self):
        for number in range(5):
            loop_id = self.passed(slug=f"race-{number}")
            results = race(lambda: self.store.record_draft_pr(OWNER, loop_id, OPENED),
                           lambda: self.store.record_draft_pr(OWNER, loop_id, NOT_CREATED))
            self.assertCountEqual(results, [True, False])
            self.assertEqual(self.store.get_loop(OWNER, loop_id)["draft_pr"], OPENED if results[0] else NOT_CREATED)

    def test_the_collect_of_the_nth_complete_run_gives_the_experiment_the_state_complete(self):
        loop_id = self.start()
        state = lambda: self.store.get_loop(OWNER, loop_id)["experiments"][0]["state"]
        self.assertEqual(state(), "running")
        self.assertTrue(self.store.record_run_id(OWNER, loop_id, 0, 1, "kitaru-run-1"))
        self.assertFalse(self.store.collect_run(OWNER, loop_id, 0, 1, FAILED | {"run_id": "other-run"}, COLLECTED,
                                                needs_change=True, experiment_state="complete"))
        self.assertEqual(state(), "running")
        self.assertTrue(self.store.collect_run(OWNER, loop_id, 0, 1, FAILED, COLLECTED, needs_change=True,
                                               experiment_state="complete"))
        self.assertEqual(state(), "complete")

    def test_the_collect_stores_each_confirmation_state_with_its_run(self):
        for state in ("confirming", "passed", "not_passed"):
            with self.subTest(state):
                start = replace(START, slug=state, agent_id=state, idempotency_key=state)
                loop_id = self.store.start_loop(start, PLAN).loop_id
                self.assertTrue(self.store.record_run_id(OWNER, loop_id, 0, 1, f"kitaru-run-{state}"))
                result = PASSED | {"run_id": f"kitaru-run-{state}"}
                self.assertTrue(self.store.collect_run(OWNER, loop_id, 0, 1, result, COLLECTED, needs_change=False,
                                                       experiment_state=state))
                self.assertEqual(self.store.get_loop(OWNER, loop_id)["experiments"][0]["state"], state)

    def test_the_collect_of_the_second_incomplete_run_in_a_row_gives_the_experiment_the_state_incomplete(self):
        loop_id = self.start()
        self.assertTrue(self.store.record_run_id(OWNER, loop_id, 0, 1, "kitaru-run-1"))
        self.assertTrue(self.store.collect_run(OWNER, loop_id, 0, 1, FAILED, COLLECTED, needs_change=True,
                                               experiment_state="incomplete"))
        self.assertEqual(self.store.get_loop(OWNER, loop_id)["experiments"][0]["state"], "incomplete")

    def test_a_collect_that_does_not_complete_the_experiment_leaves_it_running(self):
        loop_id = self.start()
        self.collect_control(loop_id)
        self.assertEqual(self.store.get_loop(OWNER, loop_id)["experiments"][0]["state"], "running")

    def test_a_loop_lock_is_held_by_one_caller_at_a_time(self):
        loop_id = self.start()
        held = self.store.lock_loop(loop_id)
        self.assertIsNotNone(held)
        self.assertIsNone(self.store.lock_loop(loop_id))
        other = self.store.lock_loop("another-loop")
        self.assertIsNotNone(other)
        other.release()
        held.release()
        again = self.store.lock_loop(loop_id)
        self.assertIsNotNone(again)
        again.release()

    def test_racing_lock_attempts_let_one_through(self):
        loop_id = self.start()
        locks = race(*[lambda: self.store.lock_loop(loop_id)] * 4)
        taken = [lock for lock in locks if lock is not None]
        self.assertEqual(len(taken), 1)
        taken[0].release()

    def test_compare_and_set_honors_expected_status_and_terminal_pairs(self):
        loop_id = self.start()
        for status, outcome in (("completed", "not-an-outcome"), ("completed", "error"), ("failed", None)):
            with self.subTest(status=status, outcome=outcome), self.assertRaises(ValueError):
                self.store.transition(OWNER, loop_id, ("running",), status, outcome)
        self.assertFalse(self.store.transition(OWNER, loop_id, ("failed",), "completed", "passed"))
        self.assertTrue(self.store.transition(OWNER, loop_id, ("running",), "cancelled", "stopped_by_user", "User"))
        self.assertFalse(self.store.transition(OWNER, loop_id, ("running",), "completed", "passed"))
        self.assertFalse(self.store.transition(OWNER, loop_id, ("cancelled",), "completed", "passed"))
        final = self.store.get_loop(OWNER, loop_id)
        self.assertEqual((final["status"], final["outcome"], final["reason"]), ("cancelled", "stopped_by_user", "User"))

    def test_the_latest_start_request_is_recorded_until_the_run_has_an_id(self):
        loop_id = self.start()
        self.assertTrue(self.store.record_start_sent(OWNER, loop_id, 0, 1, COLLECTED))
        self.assertEqual(self.store.get_loop(OWNER, loop_id)["experiments"][0]["runs"][0]["start_sent_at"], COLLECTED)
        self.assertTrue(self.store.record_run_id(OWNER, loop_id, 0, 1, "kitaru-run-1"))
        self.assertFalse(self.store.record_start_sent(OWNER, loop_id, 0, 1, COLLECTED))

    def poll(self, loop_id, secret_hash=SECRET_HASH, *, at=POLLED, version=1, **options):
        return self.store.record_poll(loop_id, secret_hash, version, at, **options)

    def open_run(self, loop_id, deadline=DEADLINE):
        self.assertTrue(self.store.record_run_id(OWNER, loop_id, 0, 1, "kitaru-run-1"))
        self.seed_assignments(loop_id, 0, 1, deadline, WORKERS)

    def test_a_loop_task_gets_the_next_attempt_of_its_loop(self):
        loop_id = self.start()
        self.assertIsNone(self.store.latest_loop_task(loop_id))
        self.assertIsNone(self.store.add_loop_task("account-2", loop_id, SECRET_HASH))
        self.assertEqual(self.store.add_loop_task(OWNER, loop_id, SECRET_HASH), 1)
        task = self.store.latest_loop_task(loop_id)
        self.assertEqual(
            (task["attempt"], task["secret_hash"], task["state"], task["experiment_number"], task["run_number"]),
            (1, SECRET_HASH, "starting", None, None))
        for empty in ("task_arn", "task_definition_arn", "first_poll_at", "last_poll_at", "contract_version",
                      "stop_reason"):
            self.assertIsNone(task[empty], empty)
        self.assertIsNotNone(task["created_at"])
        self.assertEqual(self.store.add_loop_task(OWNER, loop_id, "b" * 64, experiment=0, run=1), 2)
        task = self.store.latest_loop_task(loop_id)
        self.assertEqual((task["attempt"], task["experiment_number"], task["run_number"]), (2, 0, 1))
        self.assertTrue(self.store.transition(OWNER, loop_id, ("running",), "cancelled", "stopped_by_user"))
        self.assertIsNone(self.store.add_loop_task(OWNER, loop_id, "c" * 64))

    def test_a_good_poll_makes_the_loop_task_alive_and_records_its_times(self):
        loop_id = self.start()
        self.store.add_loop_task(OWNER, loop_id, SECRET_HASH)
        self.assertEqual(self.poll(loop_id), PollResult())
        task = self.store.latest_loop_task(loop_id)
        self.assertEqual((task["state"], task["first_poll_at"], task["last_poll_at"], task["contract_version"]),
                         ("alive", POLLED, POLLED, 1))
        later = POLLED + timedelta(seconds=10)
        self.assertEqual(self.poll(loop_id, at=later), PollResult())
        task = self.store.latest_loop_task(loop_id)
        self.assertEqual((task["state"], task["first_poll_at"], task["last_poll_at"]), ("alive", POLLED, later))

    def test_only_the_secret_of_the_newest_loop_task_is_accepted(self):
        loop_id = self.start()
        self.assertFalse(self.store.accepts_loop_task(loop_id, SECRET_HASH))
        self.assertIsNone(self.poll(loop_id))
        self.store.add_loop_task(OWNER, loop_id, SECRET_HASH)
        self.assertTrue(self.store.accepts_loop_task(loop_id, SECRET_HASH))
        self.assertFalse(self.store.accepts_loop_task(loop_id, "b" * 64))
        self.assertFalse(self.store.accepts_loop_task("no-such-loop", SECRET_HASH))
        self.assertIsNone(self.poll(loop_id, "b" * 64))
        self.assertIsNone(self.poll("no-such-loop"))
        self.assertEqual(self.store.latest_loop_task(loop_id)["state"], "starting")
        self.store.add_loop_task(OWNER, loop_id, "b" * 64)
        self.assertFalse(self.store.accepts_loop_task(loop_id, SECRET_HASH))
        self.assertIsNone(self.poll(loop_id))
        self.assertEqual(self.poll(loop_id, "b" * 64), PollResult())

    def test_the_last_poll_ends_the_secret(self):
        loop_id = self.start()
        self.store.add_loop_task(OWNER, loop_id, SECRET_HASH)
        self.open_run(loop_id)
        self.assertEqual(self.poll(loop_id, last=True), PollResult())
        task = self.store.latest_loop_task(loop_id)
        self.assertEqual((task["state"], task["last_poll_at"]), ("exited", POLLED))
        self.assertFalse(self.store.accepts_loop_task(loop_id, SECRET_HASH))
        self.assertIsNone(self.poll(loop_id))

    def test_an_ended_loop_task_and_an_ended_loop_refuse_the_secret(self):
        loop_id = self.start()
        self.store.add_loop_task(OWNER, loop_id, SECRET_HASH)
        with self.assertRaises(ValueError):
            self.store.end_loop_task(loop_id, 1, "alive")
        self.assertFalse(self.store.end_loop_task(loop_id, 2, "stopped"))
        self.assertTrue(self.store.end_loop_task(loop_id, 1, "stopped", "The Loop ended."))
        self.assertFalse(self.store.end_loop_task(loop_id, 1, "exited"))
        task = self.store.latest_loop_task(loop_id)
        self.assertEqual((task["state"], task["stop_reason"]), ("stopped", "The Loop ended."))
        self.assertIsNone(self.poll(loop_id))

        self.store.add_loop_task(OWNER, loop_id, "b" * 64)
        self.assertTrue(self.store.transition(OWNER, loop_id, ("running",), "completed", "max_experiments"))
        self.assertFalse(self.store.accepts_loop_task(loop_id, "b" * 64))
        self.assertIsNone(self.poll(loop_id, "b" * 64))
        self.assertEqual(self.store.latest_loop_task(loop_id)["state"], "starting")

    def test_a_refused_contract_version_is_a_failed_start_with_its_reason(self):
        loop_id = self.start()
        self.store.add_loop_task(OWNER, loop_id, SECRET_HASH)
        self.open_run(loop_id)
        self.assertIsNone(self.poll(loop_id, "b" * 64, version=7, refused_reason="Version 7 is refused."))
        self.assertEqual(self.store.latest_loop_task(loop_id)["state"], "starting")
        self.assertEqual(self.poll(loop_id, version=7, refused_reason="Version 7 is refused."), PollResult())
        task = self.store.latest_loop_task(loop_id)
        self.assertEqual((task["state"], task["contract_version"], task["stop_reason"], task["first_poll_at"]),
                         ("failed_start", 7, "Version 7 is refused.", None))
        self.assertEqual(self.poll(loop_id), PollResult())
        self.assertTrue(self.store.end_loop_task(loop_id, 1, "failed_start", task["stop_reason"], terminal_failure=True))
        self.assertIsNone(self.poll(loop_id))

    def test_a_poll_reads_the_assignments_of_the_open_run(self):
        loop_id = self.start()
        self.store.add_loop_task(OWNER, loop_id, SECRET_HASH)
        self.seed_assignments(loop_id, 0, 1, DEADLINE, WORKERS)
        # The Run has no Kitaru ID yet, so it is not open.
        self.assertEqual(self.poll(loop_id), PollResult())
        self.assertTrue(self.store.record_run_id(OWNER, loop_id, 0, 1, "kitaru-run-1"))
        first = self.poll(loop_id)
        self.assertEqual((first.run_deadline, first.assignments), (DEADLINE, ASSIGNMENTS))
        # The poll reads state. It is not a queue.
        self.assertEqual(self.poll(loop_id, at=POLLED + timedelta(seconds=5)), first)
        self.assertNotIn("token-1", repr(first))
        self.assertEqual(self.poll(loop_id, at=DEADLINE), PollResult())
        self.assertEqual(self.poll(loop_id), first)
        self.assertTrue(self.store.collect_run(OWNER, loop_id, 0, 1, PASSED, COLLECTED, needs_change=False))
        self.assertEqual(self.poll(loop_id), PollResult())
        self.assertTrue(self.store.add_run(OWNER, loop_id, 0, 2, PLAN))
        self.assertEqual(self.poll(loop_id), PollResult())

    def test_an_open_run_with_no_deadline_gives_no_assignment(self):
        loop_id = self.start()
        self.store.add_loop_task(OWNER, loop_id, SECRET_HASH)
        self.open_run(loop_id, deadline=None)
        self.assertEqual(self.poll(loop_id), PollResult())

    # The workers of a Run.

    def worker(self, number: int, expires=DEADLINE) -> RunWorker:
        return RunWorker(f"job-{number}", f"worker-{number}", f"token-{number}", expires)

    def test_a_worker_is_stored_for_a_job_of_an_open_run_one_time(self):
        loop_id = self.start()
        # The Run has no Kitaru ID yet, so it has no job.
        self.assertFalse(self.store.add_run_worker(OWNER, loop_id, 0, 1, self.worker(1)))
        self.assertTrue(self.store.record_run_id(OWNER, loop_id, 0, 1, "kitaru-run-1"))
        self.assertFalse(self.store.add_run_worker("account-2", loop_id, 0, 1, self.worker(1)))
        self.assertTrue(self.store.add_run_worker(OWNER, loop_id, 0, 1, self.worker(1)))
        self.assertFalse(self.store.add_run_worker(OWNER, loop_id, 0, 1, RunWorker("job-1", "worker-9", "token-9", DEADLINE)))
        self.assertEqual(self.store.run_workers(OWNER, loop_id, 0, 1), [{
            "job_id": "job-1", "worker_id": "worker-1", "has_token": True, "token_expires_at": DEADLINE,
            "worker_deleted_at": None,
        }])
        self.assertEqual(self.store.run_workers("account-2", loop_id, 0, 1), [])
        self.assertNotIn("token-1", repr(self.worker(1)))

    def test_the_deadline_of_a_run_is_the_expiry_of_its_first_worker(self):
        loop_id = self.start()
        self.store.add_loop_task(OWNER, loop_id, SECRET_HASH)
        self.assertTrue(self.store.record_run_id(OWNER, loop_id, 0, 1, "kitaru-run-1"))
        self.assertIsNone(self.store.get_loop(OWNER, loop_id)["experiments"][0]["runs"][0]["deadline_at"])
        self.assertTrue(self.store.add_run_worker(OWNER, loop_id, 0, 1, self.worker(2)))
        later = DEADLINE + timedelta(minutes=5)
        self.assertTrue(self.store.add_run_worker(OWNER, loop_id, 0, 1, self.worker(1, later)))
        self.assertFalse(self.store.add_run_worker(OWNER, loop_id, 0, 1, self.worker(1, DEADLINE - timedelta(minutes=5))))
        self.assertEqual(self.store.get_loop(OWNER, loop_id)["experiments"][0]["runs"][0]["deadline_at"], DEADLINE)
        poll = self.poll(loop_id)
        self.assertEqual((poll.run_deadline, poll.assignments), (DEADLINE, ASSIGNMENTS))

    def provisional(self, loop_id, owner=OWNER):
        """The stored Provisional results of each Run of the Control Experiment."""
        return [run["provisional"] for run in self.store.get_loop(owner, loop_id)["experiments"][0]["runs"]]

    def test_the_provisional_results_of_an_open_run_are_stored_and_read_with_the_loop_and_with_the_run(self):
        loop_id = self.start()
        self.assertEqual(self.provisional(loop_id), [None])
        updated_at = self.store.get_loop(OWNER, loop_id)["updated_at"]
        self.assertTrue(self.store.record_provisional(OWNER, loop_id, 0, 1, []))
        self.assertEqual(self.provisional(loop_id), [[]])
        self.assertTrue(self.store.record_provisional(OWNER, loop_id, 0, 1, PROVISIONAL))
        self.assertEqual(self.provisional(loop_id), [PROVISIONAL])
        # A read for an account that is not the Loop owner passes no account.
        self.assertEqual(self.provisional(loop_id, None), [PROVISIONAL])
        self.assertEqual(self.store.get_run(None, loop_id, 0, 1)["provisional"], PROVISIONAL)
        # A Provisional result decides nothing, so the write is not a change of the Loop.
        self.assertEqual(self.store.get_loop(OWNER, loop_id)["updated_at"], updated_at)

    def test_only_the_loop_owner_stores_provisional_results_and_only_for_a_run_that_exists(self):
        loop_id = self.start()
        self.assertFalse(self.store.record_provisional("account-2", loop_id, 0, 1, PROVISIONAL))
        self.assertFalse(self.store.record_provisional(OWNER, loop_id, 0, 2, PROVISIONAL))
        self.assertFalse(self.store.record_provisional(OWNER, loop_id, 1, 1, PROVISIONAL))
        self.assertEqual(self.provisional(loop_id), [None])

    def test_a_collect_clears_the_provisional_results_and_a_run_with_a_result_gets_none(self):
        loop_id = self.start()
        self.assertTrue(self.store.record_run_id(OWNER, loop_id, 0, 1, "kitaru-run-1"))
        self.assertTrue(self.store.record_provisional(OWNER, loop_id, 0, 1, PROVISIONAL))
        self.assertTrue(self.store.collect_run(OWNER, loop_id, 0, 1, PASSED, COLLECTED, needs_change=False))
        self.assertEqual(self.provisional(loop_id), [None])
        self.assertFalse(self.store.record_provisional(OWNER, loop_id, 0, 1, PROVISIONAL))
        self.assertEqual(self.provisional(loop_id), [None])
        # The Run after it is open, so only that Run gets Provisional results.
        self.assertTrue(self.store.add_run(OWNER, loop_id, 0, 2, PLAN))
        self.assertTrue(self.store.record_provisional(OWNER, loop_id, 0, 2, PROVISIONAL))
        self.assertEqual(self.provisional(loop_id), [None, PROVISIONAL])

    def test_the_end_of_a_loop_clears_the_provisional_results_and_its_runs_get_none(self):
        loop_id = self.start()
        self.assertTrue(self.store.record_provisional(OWNER, loop_id, 0, 1, PROVISIONAL))
        self.assertTrue(self.store.transition(OWNER, loop_id, ("running",), "cancelled", "stopped_by_user"))
        self.assertEqual(self.provisional(loop_id), [None])
        self.assertFalse(self.store.record_provisional(OWNER, loop_id, 0, 1, PROVISIONAL))
        self.assertEqual(self.provisional(loop_id), [None])
        self.assertIsNone(self.store.get_run(OWNER, loop_id, 0, 1)["provisional"])

    def test_a_read_gives_provisional_results_only_for_the_open_run(self):
        loop_id = self.start()
        self.assertTrue(self.store.record_run_id(OWNER, loop_id, 0, 1, "kitaru-run-1"))
        self.assertTrue(self.store.collect_run(OWNER, loop_id, 0, 1, PASSED, COLLECTED, needs_change=False))
        self.assertTrue(self.store.add_run(OWNER, loop_id, 0, 2, PLAN))
        # A backend from before migration 16 collects a Run and ends a Loop with no write to the column.
        self.leave_provisional(loop_id)
        self.assertEqual(self.provisional(loop_id), [None, PROVISIONAL])
        self.assertEqual([loop["experiments"][0]["runs"][0]["provisional"] for loop in self.store.list_loops(OWNER)],
                         [None])
        self.assertIsNone(self.store.get_run(OWNER, loop_id, 0, 1)["provisional"])
        self.assertEqual(self.store.get_run(OWNER, loop_id, 0, 2)["provisional"], PROVISIONAL)
        self.assertTrue(self.store.transition(OWNER, loop_id, ("running",), "cancelled", "stopped_by_user"))
        self.leave_provisional(loop_id)
        self.assertEqual(self.provisional(loop_id), [None, None])
        self.assertIsNone(self.store.get_run(OWNER, loop_id, 0, 2)["provisional"])

    def test_a_collect_erases_the_tokens_and_makes_the_workers_of_the_run_ready_to_delete(self):
        loop_id = self.start()
        self.assertTrue(self.store.record_run_id(OWNER, loop_id, 0, 1, "kitaru-run-1"))
        for number in (2, 1):
            self.assertTrue(self.store.add_run_worker(OWNER, loop_id, 0, 1, self.worker(number)))
        # The Run is open, so it needs its workers.
        self.assertEqual(self.store.workers_to_delete(OWNER, loop_id), [])
        self.assertTrue(self.store.collect_run(OWNER, loop_id, 0, 1, PASSED, COLLECTED, needs_change=False))
        self.assertEqual([row["has_token"] for row in self.store.run_workers(OWNER, loop_id, 0, 1)], [False, False])
        self.assertFalse(self.store.add_run_worker(OWNER, loop_id, 0, 1, self.worker(3)))
        self.assertEqual(self.store.workers_to_delete("account-2", loop_id), [])
        self.assertEqual(self.store.workers_to_delete(OWNER, loop_id), [
            {"experiment_number": 0, "run_number": 1, "job_id": "job-1", "worker_id": "worker-1"},
            {"experiment_number": 0, "run_number": 1, "job_id": "job-2", "worker_id": "worker-2"},
        ])
        self.assertFalse(self.store.record_worker_deleted("account-2", loop_id, 0, 1, "job-1", POLLED))
        self.assertTrue(self.store.record_worker_deleted(OWNER, loop_id, 0, 1, "job-1", POLLED))
        self.assertFalse(self.store.record_worker_deleted(OWNER, loop_id, 0, 1, "job-1", DEADLINE))
        self.assertEqual([row["worker_deleted_at"] for row in self.store.run_workers(OWNER, loop_id, 0, 1)], [POLLED, None])
        self.assertEqual([row["job_id"] for row in self.store.workers_to_delete(OWNER, loop_id)], ["job-2"])

    def test_the_end_of_a_loop_erases_the_tokens_and_makes_each_worker_ready_to_delete(self):
        loop_id = self.start()
        self.assertTrue(self.store.record_run_id(OWNER, loop_id, 0, 1, "kitaru-run-1"))
        self.assertTrue(self.store.add_run_worker(OWNER, loop_id, 0, 1, self.worker(1)))
        self.assertTrue(self.store.transition(OWNER, loop_id, ("running",), "cancelled", "stopped_by_user"))
        self.assertEqual([row["has_token"] for row in self.store.run_workers(OWNER, loop_id, 0, 1)], [False])
        self.assertEqual([row["job_id"] for row in self.store.workers_to_delete(OWNER, loop_id)], ["job-1"])
        self.assertTrue(self.store.record_worker_deleted(OWNER, loop_id, 0, 1, "job-1", POLLED))
        self.assertEqual(self.store.workers_to_delete(OWNER, loop_id), [])


class MemoryStoreTest(StoreContract, unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()

    def seed_assignments(self, *run):
        self.store.seed_assignments(*run)

    def leave_provisional(self, loop_id):
        """Put Provisional results on each Run of the Loop, with no check of the Run or of the Loop."""
        self.store.leave_provisional(loop_id, PROVISIONAL)


@unittest.skipUnless(os.environ.get("EVALVE_TEST_DB_HOST"), "set EVALVE_TEST_DB_HOST to test against PostgreSQL")
class PostgresStoreTest(StoreContract, unittest.TestCase):
    def setUp(self):
        self.settings = settings(
            db_host=os.environ["EVALVE_TEST_DB_HOST"],
            db_port=int(os.environ.get("EVALVE_TEST_DB_PORT", "5432")),
            db_user=os.environ.get("EVALVE_TEST_DB_USER", "postgres"),
            db_password=os.environ.get("EVALVE_TEST_DB_PWD", "postgres"),
            db_name=f"evalve_test_{uuid4().hex[:12]}",
            db_ssl_mode="disable", db_ssl_ca=None,
        )
        self.addCleanup(self.drop_database)
        create_database(self.settings)
        migrations.migrate(self.settings)
        self.store = PostgresStore(self.settings)

    def drop_database(self):
        opts = database.connection_options(self.settings, database.MAINTENANCE_DATABASE)
        with psycopg.connect(**opts, autocommit=True) as connection:
            connection.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(self.settings.db_name)))

    def connect(self):
        return psycopg.connect(**database.connection_options(self.settings, self.settings.db_name))

    def leave_provisional(self, loop_id):
        """Put Provisional results on each Run of the Loop, with no check of the Run or of the Loop."""
        with self.connect() as connection:
            connection.execute("UPDATE runs SET provisional = %s WHERE loop_id = %s", (Jsonb(PROVISIONAL), loop_id))

    def test_a_new_replay_format_rebuilds_chunks_without_another_control_run(self):
        loop_id = self.start()
        self.collect_control(loop_id)
        key = ReplayKey(loop_id, 0, 1, "replay-1")
        old, new = "a" * 8200, "b" * 5000
        with patch("evalve_backend.store.REPLAY_CHUNK_FORMAT_VERSION", 1):
            self.store.save_replay_chunks(key, 1, "old", old)
        with patch("evalve_backend.store.REPLAY_CHUNK_FORMAT_VERSION", 2):
            self.assertIsNone(self.store.get_replay_chunk(key, 4500))
            self.store.save_replay_chunks(key, 1, "new", new)
        with patch("evalve_backend.store.REPLAY_CHUNK_FORMAT_VERSION", 1):
            self.assertIsNone(self.store.get_replay_chunk(key, 0))
            self.store.save_replay_chunks(key, 1, "old", old)
        with patch("evalve_backend.store.REPLAY_CHUNK_FORMAT_VERSION", 2):
            self.assertEqual(self.store.get_replay_chunk(key, 4500), {
                "text": new[4500:], "total_characters": len(new), "revision": "new",
            })
            self.assertEqual(self.store.get_replay_chunk(key, 8000)["text"], "")

    def test_replay_schema_and_chunk_size_changes_each_invalidate_persisted_chunks(self):
        loop_id = self.start()
        self.collect_control(loop_id)
        extended = create_model("ReplayEvidence", __base__=ReplayEvidence, annotation=(str | None, None))
        old_size = store.REPLAY_CHUNK_CHARACTERS
        for model, size in ((extended, old_size), (ReplayEvidence, old_size // 2)):
            with self.subTest(size=size, model=model):
                key = ReplayKey(loop_id, 0, 1, f"replay-{size}")
                original = "a" * (2 * old_size + 1)
                self.store.save_replay_chunks(key, 1, "original", original)
                layout = store._replay_chunk_layout(model, size)
                self.assertNotEqual(layout, store.REPLAY_CHUNK_LAYOUT)
                with (patch.object(store, "REPLAY_CHUNK_LAYOUT", layout),
                      patch.object(store, "REPLAY_CHUNK_CHARACTERS", size)):
                    self.assertIsNone(self.store.get_replay_chunk(key, 0))
                    updated = "b" * (size + 50)
                    self.store.save_replay_chunks(key, 1, "updated", updated)
                    self.assertEqual(self.store.get_replay_chunk(key, size - 5), {
                        "revision": "updated", "total_characters": len(updated), "text": updated[size - 5:],
                    })
                    self.assertEqual(self.store.get_replay_chunk(key, 2 * size)["text"], "")
                self.assertIsNone(self.store.get_replay_chunk(key, 0))

    def seed_assignments(self, loop_id, experiment, run, deadline, workers):
        # Rows that `add_run_worker` does not permit, for example a worker with no token.
        with self.connect() as connection:
            connection.execute("""
                UPDATE runs SET deadline_at = %s WHERE loop_id = %s AND experiment_number = %s AND number = %s
            """, (deadline, loop_id, experiment, run))
            for job_id, worker_id, token in workers:
                connection.execute("""
                    INSERT INTO run_workers (loop_id, experiment_number, run_number, job_id, worker_id, worker_token)
                    VALUES (%s, %s, %s, %s, %s, %s)
                """, (loop_id, experiment, run, job_id, worker_id, token))

    def test_reopened_store_recovers_experiments_and_runs(self):
        loop_id = self.start()
        self.collect_control(loop_id)
        self.assertTrue(self.store.add_experiment(OWNER, loop_id, 1, {"model": "b"}, "Try B", PLAN))
        before = self.store.get_loop(OWNER, loop_id)
        self.assertEqual(migrations.migrate(self.settings), ())
        reopened = PostgresStore(self.settings)
        self.assertEqual(reopened.get_loop(OWNER, loop_id), before)
        self.assertEqual(reopened.get_run(OWNER, loop_id, 0, 1)["evidence"], FAILED["rows"])
        self.assertIsNone(reopened.get_run(OWNER, loop_id, 1, 1)["run_id"])

    def test_a_reopened_store_keeps_the_evaluators_that_apply_to_no_session_of_an_ended_loop(self):
        start, loop_id = self.two_evaluator_start()
        unused = [{"evaluator": "tone@2", "reason": "It applies to no session."}]
        self.assertTrue(self.store.record_run_id(OWNER, loop_id, 0, 1, "kitaru-run-1"))
        self.assertTrue(self.store.collect_run(OWNER, loop_id, 0, 1, FAILED, COLLECTED, needs_change=False,
                                               unused_evaluators=unused))
        self.assertTrue(self.store.transition(OWNER, loop_id, ("running",), "completed", "already_passing"))
        reopened = PostgresStore(self.settings).get_loop(OWNER, loop_id)
        self.assertEqual(reopened["preflight"]["removed_evaluators"], unused)
        self.assertEqual(reopened["config"]["evaluators"], start.config["evaluators"])

    def test_concurrent_starts_return_one_loop_and_one_run(self):
        first, second = race(lambda: self.store.start_loop(START, PLAN), lambda: self.store.start_loop(START, PLAN))
        self.assertCountEqual((first.disposition, second.disposition), ("created", "replayed"))
        self.assertEqual(first.loop_id, second.loop_id)
        self.assertEqual(len(self.store.list_loops(OWNER)), 1)
        with self.connect() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM runs").fetchone(), (1,))

    def test_only_one_concurrent_terminal_transition_wins(self):
        loop_id = self.start()
        complete, cancel = race(
            lambda: self.store.transition(OWNER, loop_id, ("running",), "completed", "passed"),
            lambda: self.store.transition(OWNER, loop_id, ("running",), "cancelled", "stopped_by_user"),
        )
        self.assertNotEqual(complete, cancel)
        final = self.store.get_loop(OWNER, loop_id)
        expected = ("completed", "passed") if complete else ("cancelled", "stopped_by_user")
        self.assertEqual((final["status"], final["outcome"]), expected)

    def test_database_rejects_invalid_pairs_even_without_store(self):
        loop_id = self.start()
        for status, outcome in (("running", "passed"), ("completed", None), ("running-ish", None),
                                ("failed", "passed"), ("completed", "not-an-outcome"),
                                ("completed", "max_runs"), ("completed", "stopped_idle")):
            with self.subTest(status=status, outcome=outcome):
                with self.assertRaises(CheckViolation), self.connect() as connection:
                    connection.execute("UPDATE loops SET status = %s, outcome = %s WHERE id = %s",
                                       (status, outcome, loop_id))
        pairs = set(loop_rules.END_STATES.values()) | {("completed", "passed"), ("completed", "already_passing")}
        for status, outcome in pairs:
            with self.subTest(status=status, outcome=outcome), self.connect() as connection:
                connection.execute("UPDATE loops SET status = %s, outcome = %s WHERE id = %s",
                                   (status, outcome, loop_id))

    def test_concurrent_candidate_acceptance_commits_one_experiment_and_run(self):
        loop_id = self.start()
        self.collect_control(loop_id)

        def propose(model):
            return self.store.add_experiment(OWNER, loop_id, 1, {"model": model}, f"Try {model}", PLAN)

        first, second = race(lambda: propose("b"), lambda: propose("c"))
        self.assertNotEqual(first, second)
        loop = self.store.get_loop(OWNER, loop_id)
        self.assertIsNone(loop["waiting_since"])
        self.assertEqual([item["number"] for item in loop["experiments"]], [0, 1])
        saved = loop["experiments"][1]
        self.assertEqual(saved["override"], {"model": "b" if first else "c"})
        self.assertEqual([run["number"] for run in saved["runs"]], [1])

    def test_a_kitaru_run_id_cannot_be_recorded_twice(self):
        loop_id = self.start()
        self.collect_control(loop_id, PASSED, needs_change=False)
        self.assertTrue(self.store.add_run(OWNER, loop_id, 0, 2, PLAN))
        self.assertFalse(self.store.record_run_id(OWNER, loop_id, 0, 2, "kitaru-run-1"))
        self.assertIsNone(self.store.get_run(OWNER, loop_id, 0, 2)["run_id"])

    def test_failed_first_run_rolls_back_loop_and_candidate(self):
        invalid = replace(PLAN, estimated_cost_usd=Decimal("-0.10"))
        with self.assertRaises(CheckViolation):
            self.store.start_loop(START, invalid)
        self.assertEqual(self.store.list_loops(OWNER), [])
        self.assertIsNone(self.store.find_start(OWNER, START.idempotency_key, START.request_hash))
        loop_id = self.start()
        self.collect_control(loop_id)
        with self.assertRaises(CheckViolation):
            self.store.add_experiment(OWNER, loop_id, 1, {"model": "b"}, "Try B", invalid)
        waiting = self.store.get_loop(OWNER, loop_id)
        self.assertEqual(waiting["waiting_since"], COLLECTED)
        self.assertEqual([exp["number"] for exp in waiting["experiments"]], [0])

    def seed_legacy_loop(self, start=START):
        """Insert a Loop with its Control Run on a schema older than task sizing."""
        loop_id = str(uuid4())
        with self.connect() as connection:
            connection.execute("""
                INSERT INTO loops (id, owner_account_id, name, slug, agent_id,
                                   config, preflight, idempotency_key, request_hash)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (loop_id, start.owner_account_id, start.name, start.slug, start.agent_id,
                  Jsonb(start.config), Jsonb(start.preflight), start.idempotency_key, start.request_hash))
            connection.execute("""
                INSERT INTO experiments (loop_id, number, name, override, change)
                VALUES (%s, 0, %s, '{}'::jsonb, 'Unchanged control')
            """, (loop_id, f"evalve-{loop_id}-exp-0"))
            connection.execute("""
                INSERT INTO runs (loop_id, experiment_number, number, estimated_cost_usd,
                                  cohort_version_id, agent_version_id, submit_started_at)
                VALUES (%s, 0, 1, %s, %s, %s, %s)
            """, (loop_id, PLAN.estimated_cost_usd, PLAN.cohort_version_id, PLAN.agent_version_id, PLAN.submit_started_at))
        return loop_id

    def test_migration_preserves_undated_judge_reports_and_dates_new_ones(self):
        self.drop_database()
        create_database(self.settings)
        with patch.object(migrations, "MIGRATIONS", migrations.MIGRATIONS[:13]):
            migrations.migrate(self.settings)
        task = uuid4()
        calls = [{"call_id": "undated"}]
        self.assertEqual(self.store.record_judge_usage(task, 1, calls), "saved")
        migrations.migrate(self.settings)
        self.assertEqual(self.store.record_judge_usage(task, 1, calls), "replayed")
        self.assertEqual(self.store.record_judge_usage(task, 2, calls), "saved")
        attempts = self.store.judge_usage_for_tasks({task})
        self.assertEqual(attempts[str(task), 1], calls)
        self.assertIn("started_at", attempts[str(task), 2][0])

    def test_migration_adds_a_nullable_task_size_and_start_persists_it_once(self):
        self.drop_database()
        create_database(self.settings)
        with patch.object(migrations, "MIGRATIONS", migrations.MIGRATIONS[:7]):
            migrations.migrate(self.settings)
        legacy_id = self.seed_legacy_loop()
        self.assertEqual(migrations.migrate(self.settings), (8, 9, 10, 11, 12, 13, 14, 15, 16))
        self.assertIsNone(self.store.get_loop(OWNER, legacy_id)["task_size"])
        self.assertEqual(read_task_size(self.store.get_loop(OWNER, legacy_id), None),
                         TaskSize(1024, 4096, 10, "default"))

        size = TaskSize(4096, 8192, 8, "sized")
        start = replace(START, slug="sized", idempotency_key="sized", task_size=size)
        result = self.store.start_loop(start, PLAN)
        retry = self.store.start_loop(replace(start, task_size=TaskSize(8192, 16384, 10, "sized")), PLAN)
        self.assertEqual(retry, StartResult("replayed", result.loop_id))
        self.assertEqual(read_task_size(PostgresStore(self.settings).get_loop(OWNER, result.loop_id), None), size)

    def test_migrations_serialize_and_preserve_pilot_table(self):
        self.drop_database()
        create_database(self.settings)
        with self.connect() as connection:
            connection.execute("CREATE TABLE evalve_loops (slug text PRIMARY KEY)")
            connection.execute("INSERT INTO evalve_loops VALUES ('pilot')")
        results = race(lambda: migrations.migrate(self.settings), lambda: migrations.migrate(self.settings))
        self.assertCountEqual(results, [(1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16), ()])
        with self.connect() as connection:
            versions = connection.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()
            self.assertEqual(versions, [(1,), (2,), (3,), (4,), (5,), (6,), (7,), (8,), (9,), (10,), (11,), (12,), (13,), (14,), (15,), (16,)])
            self.assertEqual(connection.execute("SELECT slug FROM evalve_loops").fetchone(), ("pilot",))

    def test_upgrade_indexes_existing_loops_across_owners(self):
        self.drop_database()
        create_database(self.settings)
        with patch.object(migrations, "MIGRATIONS", migrations.MIGRATIONS[:1]):
            self.assertEqual(migrations.migrate(self.settings), (1,))
        loop_id = self.seed_legacy_loop()
        other = self.seed_legacy_loop(replace(START, owner_account_id="account-2", slug="other"))
        self.assertEqual(migrations.migrate(self.settings), (2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16))
        self.assertEqual(migrations.migrate(self.settings), ())
        with self.connect() as connection:
            index, = connection.execute("SELECT pg_get_indexdef('loops_created'::regclass)").fetchone()
            self.assertIn("USING btree (created_at DESC, id DESC)", index)
        first, = self.store.list_loops(None, limit=1)
        self.assertEqual(first["loop_id"], other)
        second, = self.store.list_loops(None, limit=1, before=(first["created_at"], first["loop_id"]))
        self.assertEqual(second["loop_id"], loop_id)

    def test_loop_task_tables_arrive_on_a_database_that_holds_loops(self):
        self.drop_database()
        create_database(self.settings)
        with patch.object(migrations, "MIGRATIONS", migrations.MIGRATIONS[:3]):
            self.assertEqual(migrations.migrate(self.settings), (1, 2, 3))
        loop_id = self.seed_legacy_loop()
        self.assertEqual(migrations.migrate(self.settings), (4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16))
        # The store reads and writes the new tables, so it reads the Loop only after the migration.
        self.assertIsNone(self.store.get_loop(OWNER, loop_id)["experiments"][0]["runs"][0]["deadline_at"])
        self.collect_control(loop_id)
        self.assertEqual(self.store.get_loop(OWNER, loop_id)["experiments"][0]["runs"][0]["result"]["outcome"], "complete")
        self.assertIsNone(self.store.get_run(OWNER, loop_id, 0, 1)["deadline_at"])
        with self.connect() as connection:
            for table in ("loop_tasks", "run_workers"):
                self.assertEqual(connection.execute(f"SELECT count(*) FROM {table}").fetchone(), (0,))

    def test_upgrade_pins_the_initial_task_of_an_already_running_run_without_using_step_timestamps(self):
        self.drop_database()
        create_database(self.settings)
        with patch.object(migrations, "MIGRATIONS", migrations.MIGRATIONS[:4]):
            migrations.migrate(self.settings)
        loop_id = self.seed_legacy_loop()
        self.store.add_loop_task(OWNER, loop_id, SECRET_HASH)
        self.store.record_run_id(OWNER, loop_id, 0, 1, "existing-kitaru-run")
        self.store.add_loop_task(OWNER, loop_id, "b" * 64, experiment=0, run=1)
        self.store.add_loop_task(OWNER, loop_id, "c" * 64, experiment=0, run=1)
        self.assertEqual(migrations.migrate(self.settings), (5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16))
        reopened = PostgresStore(self.settings)
        self.assertEqual(reopened.get_run(OWNER, loop_id, 0, 1)["loop_task_start_attempt"], 1)
        self.assertEqual(len(reopened.list_loop_tasks(loop_id)), 3)

    def test_the_draft_pr_column_arrives_with_no_change_to_a_stored_loop(self):
        self.drop_database()
        create_database(self.settings)
        with patch.object(migrations, "MIGRATIONS", migrations.MIGRATIONS[:6]):
            self.assertEqual(migrations.migrate(self.settings), (1, 2, 3, 4, 5, 6))
        loop_id = self.seed_legacy_loop()
        # The `collect_run` of today writes a column of a later migration, so SQL stores the collected Run here.
        with self.connect() as connection:
            connection.execute("""
                UPDATE runs SET run_id = %s, result = %s, evidence = %s, collected_at = %s WHERE loop_id = %s
            """, (FAILED["run_id"], Jsonb({key: value for key, value in FAILED.items() if key != "rows"}),
                  Jsonb(FAILED["rows"]), COLLECTED, loop_id))
            connection.execute("UPDATE loops SET waiting_since = %s WHERE id = %s", (COLLECTED, loop_id))

        def rows():
            with self.connect() as connection:
                return [connection.execute(f"SELECT to_jsonb(t) FROM {table} t").fetchall()
                        for table in ("loops", "experiments", "runs")]

        before = rows()
        self.assertEqual(migrations.migrate(self.settings), (7, 8, 9, 10, 11, 12, 13, 14, 15, 16))
        after = rows()
        (loop,), = after[0]
        self.assertIsNone(loop.pop("draft_pr"))
        self.assertIsNone(loop.pop("task_size"))
        (experiment,), = after[1]
        self.assertIsNone(experiment.pop("base_rationale"))
        (run,), = after[2]
        self.assertIsNone(run.pop("provisional"))
        self.assertEqual(after, before)
        self.assertIsNone(self.store.get_loop(OWNER, loop_id)["draft_pr"])

    def test_migration_failure_rolls_back_schema_and_stops_startup(self):
        self.drop_database()
        create_database(self.settings)
        with patch("evalve_backend.__main__.Settings.from_environment", return_value=self.settings):
            next_version = migrations.MIGRATIONS[-1][0] + 1
            broken = migrations.MIGRATIONS + ((next_version, "CREATE TABLE broken"),)
            with (patch.object(migrations, "MIGRATIONS", broken),
                  patch("evalve_backend.__main__.uvicorn.run") as serve,
                  patch("sys.stderr")):
                self.assertEqual(main(), 1)
                serve.assert_not_called()
            with self.connect() as connection:
                self.assertEqual(connection.execute("SELECT to_regclass('schema_migrations')").fetchone(), (None,))
                self.assertEqual(connection.execute("SELECT to_regclass('loops')").fetchone(), (None,))
            with patch("evalve_backend.__main__.uvicorn.run") as serve:
                self.assertEqual(main(), 0)
                serve.assert_called_once()
        self.assertEqual(migrations.migrate(self.settings), ())

    def test_loop_list_cursor_pages_within_owner(self):
        self.start()
        newer = self.store.start_loop(replace(START, slug="newer", idempotency_key="start-2"), PLAN)
        first, = self.store.list_loops(OWNER, limit=1)
        self.assertEqual(first["loop_id"], newer.loop_id)
        second, = self.store.list_loops(OWNER, limit=1, before=(first["created_at"], first["loop_id"]))
        self.assertEqual(second["slug"], START.slug)
