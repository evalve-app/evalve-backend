"""SC-692 acceptance checks with a stubbed backend and ECS client."""

import copy
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError

from scripts import sizing_benchmark as benchmark
from test_steps import START


NOW = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)
ARN = "arn:aws:ecs:us-east-1:123456789012:task/evalve/example"
LOOP_SETUP = START | {"agent_version": "studybot@4"}
ARMS = [
    {"name": "standard", "task_size": {"cpu": 1024, "memory": 4096, "max_replays": 10},
     "trials": 2, "estimated_task_seconds": 60, "estimated_model_usd": "0.02"},
    {"name": "wider", "task_size": {"cpu": 4096, "memory": 8192, "max_replays": 12},
     "trials": 2, "estimated_task_seconds": 60, "estimated_model_usd": "0.02"},
]
PROPOSAL = {"experiment": 1, "change": "Cite the rule", "system_prompt": "Cite the refund rule."}
PLAN = {"mode": "single_run", "workloads": [{"name": "studybot", "baseline": "standard", "loop": LOOP_SETUP,
                                            "arms": ARMS, "proposals": [PROPOSAL]}]}


def make_plan(mode="single_run"):
    return benchmark.Plan.model_validate(PLAN | {"mode": mode})


def run_row(*, collected=True, scored=True):
    record = {"outcome": "complete" if scored else "incomplete",
              "unscored": int(not scored), "missing_session_ids": [],
              "sessions": [{"result": "not_counted" if scored else "unscored"}],
              "cost_incomplete": not scored}
    return {
        "number": 1, "run_id": "run-1", "submit_started_at": NOW,
        "collected_at": NOW + timedelta(seconds=15) if collected else None,
        "result": record if collected else None,
    }


class FakeBackend:
    def __init__(self, *, scored=True, model="0.04", accounted=None, missing_cost=False, interrupt=False):
        self.scored = scored
        self.model = model
        self.accounted = accounted or model
        self.missing_cost = missing_cost
        self.interrupt = interrupt
        self.started = []
        self.canceled = []
        self.modes = []
        self.proposed = []
        self.accepted_proposal = False
        self.current = None

    def start(self, spec, name, key):
        loop_id = f"loop-{len(self.started) + 1}"
        self.started.append(spec.label)
        self.accepted_proposal = False
        self.current = {
            "loop_id": loop_id, "status": "running", "next": {"action": "collect"}, "outcome": None,
            "spend": {"recorded_usd": self.model, "accounted_usd": self.accounted},
            "task_size": spec.arm.task_size.model_dump() | {"reason": "override"},
            "experiments": [{"number": 0, "runs": [run_row(collected=False)]}],
            "benchmark_task_attempts": [{"attempt": 1, "task_arn": None if self.missing_cost else ARN, "state": "alive"}],
        }
        return copy.deepcopy(self.current)

    def status(self, loop_id, mode):
        self.modes.append(mode)
        if self.interrupt and mode != "observe":
            raise KeyboardInterrupt
        if mode != "observe":
            self.current["experiments"][0]["runs"] = [run_row(scored=self.scored)]
            if mode == "full_loop":
                if self.accepted_proposal:
                    self.current["status"] = "completed"
                    self.current["outcome"] = "passed"
                    self.current["experiments"].append({"number": 1, "runs": [run_row()]})
                else:
                    self.current["next"] = {"action": "needs_change", "experiment": 1}
        return copy.deepcopy(self.current)

    def propose(self, loop_id, proposal):
        self.proposed.append(proposal.model_dump(exclude_none=True))
        self.accepted_proposal = True

    def cancel(self, loop_id):
        self.canceled.append(loop_id)
        self.current.update(status="cancelled", outcome="stopped_by_user")
        return copy.deepcopy(self.current)

    def run_evidence(self, run_id):
        run = {
            "created": (NOW + timedelta(seconds=1)).isoformat(),
            "started_at": (NOW + timedelta(seconds=2)).isoformat(),
            "ended_at": (NOW + timedelta(seconds=14)).isoformat(),
            "progress": {"total": 2, "completed": 2, "failed": 0},
        }
        tasks = [
            {"kind": "agent", "attempt": 2, "started_at": NOW + timedelta(seconds=3),
             "ended_at": NOW + timedelta(seconds=11)},
            {"kind": "evaluator", "attempt": 1, "started_at": NOW + timedelta(seconds=8),
             "ended_at": NOW + timedelta(seconds=13)},
        ]
        return run, tasks


class FakeEcs:
    def describe_tasks(self, *, cluster, tasks):
        if cluster != "evalve":
            raise AssertionError(cluster)
        return {"tasks": [
            {"taskArn": arn, "createdAt": NOW, "pullStartedAt": NOW + timedelta(seconds=4),
             "stoppedAt": NOW + timedelta(seconds=62)}
            for arn in tasks
        ]}


def observation(spec, seconds, cost, eligible=True):
    return benchmark.Trial(spec, seconds=seconds, fully_scored=eligible, eligible=eligible,
                           infrastructure=benchmark.Infrastructure(Decimal(cost)), cost_bounded=True)


class SizingBenchmarkTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(benchmark, "POLL_SECONDS", 0))
        self.plan = make_plan()
        self.specs = list(benchmark.trial_order(self.plan))

    def test_plan_validation_and_alternating_order(self):
        parsed = benchmark.Plan.model_validate_json(json.dumps(PLAN))
        self.assertEqual(parsed.workloads[0].baseline, "standard")
        self.assertEqual([spec.label for spec in self.specs],
                         ["studybot/standard/1", "studybot/wider/1", "studybot/wider/2", "studybot/standard/2"])
        for invalid in ("baseline", "unpinned", "size", "pair_count"):
            with self.subTest(invalid=invalid):
                data = copy.deepcopy(PLAN)
                if invalid == "baseline":
                    data["workloads"][0]["baseline"] = "missing"
                elif invalid == "unpinned":
                    data["workloads"][0]["loop"]["agent_version"] = "studybot"
                elif invalid == "size":
                    data["workloads"][0]["arms"][0]["task_size"]["memory"] = 1
                else:
                    data["mode"] = "full_loop"
                    data["workloads"][0]["arms"][0]["trials"] = 3
                with self.assertRaises(ValidationError):
                    benchmark.Plan.model_validate(data)

    def test_cost_uses_a_minimum_and_rounds_each_clock_up_separately(self):
        size = self.specs[0].arm.task_size
        prices = self.plan.list_prices()
        cost = benchmark.task_cost(size, prices, 59.2, 60.1)
        self.assertEqual(cost.fargate, (prices.vcpu_hour + 4 * prices.gib_hour) * 60 / 3600)
        self.assertEqual(cost.ipv4, prices.ipv4_hour * 61 / 3600)

    def test_promotion_thresholds_apply_only_with_every_planned_trial_fully_scored(self):
        base = [observation(self.specs[0], 100, "0.020")]
        candidate = [observation(self.specs[1], 80, "0.025")]
        self.assertTrue(benchmark.promotion(base, candidate, (1, 1)).startswith("Pass"))
        candidate[0].seconds = 81
        self.assertTrue(benchmark.promotion(base, candidate, (1, 1)).startswith("Fail"))
        candidate[0].seconds = 80
        candidate[0].infrastructure = benchmark.Infrastructure(Decimal("0.025001"))
        self.assertTrue(benchmark.promotion(base, candidate, (1, 1)).startswith("Fail"))
        candidate[0].eligible = False
        self.assertTrue(benchmark.promotion(base, candidate, (1, 1)).startswith("Ineligible"))
        self.assertTrue(benchmark.promotion(base, [], (1, 1)).startswith("Ineligible"))

    def test_spend_cap_accounts_for_models_fargate_and_ipv4(self):
        backend = FakeBackend(model="0.04")
        results = benchmark.execute(self.plan, backend, FakeEcs(), Decimal("0.06"), 10)
        self.assertEqual(backend.started, ["studybot/standard/1"])
        first, = results.trials
        self.assertEqual(first.spend, Decimal("0.04") + first.infrastructure.fargate + first.infrastructure.ipv4)
        self.assertGreater(first.spend, Decimal("0.04"))
        self.assertEqual(len(results.skipped), 3)
        self.assertTrue(all("exceeds the remaining" in reason for _, reason in results.skipped))

    def test_spend_cap_halts_launches_when_the_prior_cost_cannot_be_bounded(self):
        backend = FakeBackend(missing_cost=True)
        results = benchmark.execute(self.plan, backend, FakeEcs(), Decimal(100), 10)
        self.assertEqual(len(backend.started), 1)
        self.assertTrue(results.halted)
        self.assertIn("stop unconfirmed", benchmark.report(self.plan, results, Decimal(100)))

    def test_single_run_cancels_even_an_incomplete_first_result_and_records_evidence(self):
        backend = FakeBackend(scored=False, model="0.01", accounted="0.04")
        trial = benchmark.run_trial(self.specs[0], self.plan, backend, FakeEcs(), 10)
        self.assertEqual(backend.modes, ["single_run", "observe"])
        self.assertEqual(backend.canceled, ["loop-1"])
        self.assertFalse(trial.eligible)
        self.assertTrue(trial.model_estimated)
        self.assertEqual(trial.model_accounted, Decimal("0.04"))
        run, = trial.runs
        self.assertEqual(run.phases, {"submission": 1, "queueing": 1, "replay": 8, "evaluation": 5, "collection": 1})
        self.assertEqual(run.replays["completed"], 2)
        self.assertEqual(run.retries, 1)
        task, = trial.tasks
        self.assertEqual((task.compute_seconds, task.ip_seconds), (58, 62))

    def test_full_loop_uses_the_same_proposal_and_never_invents_one(self):
        plan = make_plan("full_loop")
        backend = FakeBackend()
        results = benchmark.execute(plan, backend, FakeEcs(), Decimal(100), 10)
        self.assertEqual(backend.proposed, [PROPOSAL] * 4)
        self.assertEqual(backend.canceled, [])
        self.assertTrue(all(trial.eligible for trial in results.trials))
        plan.workloads[0].proposals = []
        trial = benchmark.run_trial(next(benchmark.trial_order(plan)), plan, backend, FakeEcs(), 10)
        self.assertIn("did not supply Experiment 1", trial.note)
        self.assertFalse(trial.eligible)
        self.assertTrue(backend.canceled)

    def test_a_full_loop_that_reaches_its_budget_reports_time_and_cost_without_promoting(self):
        class BudgetStop(FakeBackend):
            def status(self, loop_id, mode):
                status = super().status(loop_id, mode)
                if mode == "full_loop":
                    self.current.update(status="completed", outcome="budget_reached")
                    status.update(status="completed", outcome="budget_reached")
                return status

        plan = make_plan("full_loop")
        trial = benchmark.run_trial(next(benchmark.trial_order(plan)), plan, BudgetStop(), FakeEcs(), 10)
        self.assertEqual(trial.outcome, "budget_reached")
        self.assertTrue(trial.fully_scored)
        self.assertFalse(trial.eligible)
        self.assertIsNotNone(trial.seconds)
        self.assertGreater(trial.infrastructure.total, 0)

    def test_interrupt_cancels_active_loop_and_reports_partial_evidence(self):
        backend = FakeBackend(interrupt=True)
        results = benchmark.execute(self.plan, backend, FakeEcs(), Decimal(100), 10)
        trial, = results.trials
        self.assertEqual(backend.canceled, ["loop-1"])
        self.assertFalse(trial.eligible)
        self.assertTrue(results.halted)
        self.assertIn("Loop ID: loop-1", benchmark.report(self.plan, results, Decimal(100)))

    def test_dry_run_prints_trials_and_estimated_spend_without_services(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "plan.json"
            path.write_text(json.dumps(PLAN))
            with (redirect_stdout(io.StringIO()) as output,
                  patch.object(benchmark.sys, "argv", ["sizing_benchmark.py", str(path), "--dry-run"]),
                  patch.object(benchmark.boto3, "Session", side_effect=AssertionError),
                  patch.object(benchmark.httpx, "Client", side_effect=AssertionError)):
                self.assertEqual(benchmark.main(), 0)
            self.assertIn("studybot/standard/1", output.getvalue())
            self.assertIn("Estimated planned spend $", output.getvalue())
