"""The Loop steps: the backend moves a Loop only when the Loop owner calls it.

There is no background task and no Kitaru key of the backend's own. Each call holds the Loop's lock,
does at most one step with the caller's credential, and writes each fact to the store before the Kitaru
call that depends on it. The rules come from `loop_rules`; this module applies them.

A drive (`advance`) starts a Run. A refresh records a finished Run or an end state and starts no Run.
While Kitaru has the open Run and the Run is not terminal there, each of the two reads the Provisional
results of the Run from Kitaru and stores them (ADR 0014). They decide nothing, and an error of that
read does not fail the call.

With the executor `fargate`, a Loop task runs the Runs. The Loop steps get the executor from `create_app`;
the story sc-283 gives them the setting `EVALVE_EXECUTOR`. A drive registers one Kitaru worker for
each job of a Run and stores it, and the Loop task reads the workers as its Assignments. The Run has a
deadline, and the call that collects a Run deletes its workers. A worker token is never logged.
Before it stores a complete result, the collect checks that the workers of the Run ran each task
that gave the Run its score (the `worker_id` check). A Run that fails the check is `incomplete`. The
collect of the n-th complete Run of an Experiment gives the Experiment the state `complete` in the same
write as the result. When the collect ends the Control Experiment and the Loop waits for a
change, the evaluators that apply to no session leave the settings of the Loop in the same write as the
result, so no later Experiment runs them. Before collecting an incomplete result, agent-task attempts are checked for budget accounting; unknown claim
history retains the conservative charge. Failed-task cancellation settles before task authentication
ends and workers are deleted. Dashboard refreshes leave that retry to an owner driving call.
"""

from __future__ import annotations

import copy
import logging
from asyncio import to_thread
from collections import defaultdict
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from decimal import Decimal
from typing import Protocol, TypeVar
from uuid import UUID

import httpx

from evalve_backend import loop_rules
from evalve_backend.agent_images import AgentImageRepository
from evalve_backend.auth import Account, Credential
from evalve_backend.control_baseline import ControlBaselineError, resolve_control_baseline
from evalve_backend.executor import (
    START_SETTLES_WITHIN, AmbiguousRun, ExecutionFailed, ExperimentSpec, KitaruExecutor, RunEvidence, RunGone, RunSpec,
)
from evalve_backend.kitaru_api import (
    KitaruApi, KitaruNotFound, KitaruRejected, KitaruTransient,
)
from evalve_backend.loop_steps import PreparedStart, StepUnavailable
from evalve_backend.preflight import preflight, run_spec_hash
from evalve_backend.pricing import fill_session_cost, judge_cost, recorded_judge_cost
from evalve_backend.settings import Executor
from evalve_backend.store import RunPlan, RunWorker, Store
from evalve_backend.task_failures import LoopTaskUnavailable, terminal_failure_reason

logger = logging.getLogger(__name__)
T = TypeVar("T")

TERMINAL_RUN_STATUSES = {"completed", "failed", "canceled"}
# The terminal statuses that a run reaches by itself.
FINISHED_RUN_STATUSES = TERMINAL_RUN_STATUSES - {"canceled"}
# The `worker_id` check reads a task with one of these kinds and the status `completed`.
CHECKED_TASK_KINDS = {"agent", "evaluator"}
FOREIGN_TASKS_REASON = (
    "A worker that does not belong to this Loop ran {count} tasks of this Run. While a Loop runs, "
    "stop each worker that has an `agent` claim, an `evaluator` claim or no claim."
)


def rules_state(loop: dict) -> dict:
    """The stored Loop in the shape that `loop_rules` reads."""
    checked = loop["preflight"]
    return {
        **loop, "requested_by": checked["requested_by"], "control_model": checked.get("control_model"),
        "control_prompt": checked.get("control_prompt"), "members": checked["members"],
        "evaluators": checked["evaluator_specs"],
    }


def _task_uuid(task_id: str | None) -> UUID | None:
    if isinstance(task_id, str):
        try:
            return UUID(task_id)
        except ValueError:
            pass
    return None


def _estimate_judge(session: dict, state: dict, spec: dict, *, usage_reported: bool) -> Decimal | None:
    ref = loop_rules.evaluator_ref(spec)
    preflight = state["preflight"]
    evaluator = {
        "ref": ref, "provider": preflight.get("evaluator_providers", {}).get(ref),
        "default_model": preflight.get("judge_default_models", {}).get(ref), "usage_reported": usage_reported,
    }
    return judge_cost(session, evaluator, spec.get("params", {}), state["config"])


def _run_judge_cost(
    evidence: RunEvidence, state: dict, reports: dict[tuple[str, int], list[dict]], attempts: dict[str, int],
) -> tuple[Decimal, Decimal, list[str], list[str], set[UUID], bool]:
    """Charge Judge attempts for the evaluations that count toward the Run score."""
    reports_by_task = defaultdict(dict)
    for (task_id, attempt), calls in reports.items():
        reports_by_task[task_id][attempt] = calls
    result_ids = {replay.get("result_session_id") for replay in evidence.replays if replay.get("result_session_id")}
    recorded = estimated = Decimal(0)
    unknown, charged, evaluated = set(), set(), set()
    incomplete = False
    for row, spec in loop_rules.matching_evaluations(state["evaluators"], evidence.evaluations, result_ids):
        version_id, session_id = spec["version_id"], row["session_id"]
        ref = loop_rules.evaluator_ref(spec)
        # Older evaluation rows may omit task IDs. Their estimates use the session and evaluator.
        task_id = _task_uuid(row.get("task_id"))
        task = task_id or (session_id, version_id)
        if task in charged:
            continue
        charged.add(task)
        evaluated.add(ref)
        task_reports = reports_by_task.get(str(task_id), {})
        current_attempt = attempts.get(str(task_id), 0)
        attempts_to_estimate = {current_attempt: Decimal(0)}
        for attempt, calls in task_reports.items():
            if attempt > current_attempt:
                continue
            cost, unpriced = recorded_judge_cost(calls, row.get("created"))
            recorded += cost
            if unpriced or not calls:
                attempts_to_estimate[attempt] = cost
                incomplete |= 0 < unpriced < len(calls)
            else:
                attempts_to_estimate.pop(attempt, None)
        if not attempts_to_estimate:
            continue
        cost = _estimate_judge(evidence.sessions.get(session_id, {}), state, spec, usage_reported=bool(task_reports))
        if cost is None:
            unknown.add(ref)
            incomplete |= bool(task_reports)
        else:
            # The fallback is for a whole attempt. Add only the part above the known subtotal.
            estimated += sum(max(Decimal(0), cost - subtotal) for subtotal in attempts_to_estimate.values())
    matched_tasks = {task for task in charged if isinstance(task, UUID)}
    return recorded, estimated, sorted(unknown), sorted(evaluated), matched_tasks, incomplete



class LoopTaskLifecycle(Protocol):
    async def ensure_alive(self, loop: dict, agent_version: dict | Callable[[], Awaitable[dict]], *,
                           before_submit: bool, open_run: tuple[int, int] | None = None) -> int | None: ...

    async def stop(self, loop_id: str) -> None: ...


class NoopLoopTaskLifecycle:
    async def ensure_alive(self, loop: dict, agent_version: dict | Callable[[], Awaitable[dict]], *,
                           before_submit: bool, open_run: tuple[int, int] | None = None) -> int | None:
        pass

    async def stop(self, loop_id: str) -> None:
        pass


class KitaruLoopSteps:
    """The LoopSteps of the v1 API. The Runs are Kitaru experiment runs, on the executor of the deployment."""

    def __init__(self, kitaru: httpx.AsyncClient, store: Store, kitaru_url: str,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc), *,
                 executor: Executor = "kitaru", loop_task_lifecycle: LoopTaskLifecycle | None = None,
                 agent_images: AgentImageRepository | None = None):
        self._kitaru = kitaru
        self._store = store
        self._kitaru_url = kitaru_url
        self._clock = clock
        self._executor = executor
        # With it, the preflight also checks that the setup can run on a Loop task.
        self._agent_images = agent_images
        self._loop_task_lifecycle = (
            NoopLoopTaskLifecycle() if loop_task_lifecycle is None else loop_task_lifecycle
        )

    async def preflight(self, config: dict, account: Account, credential: Credential) -> PreparedStart:
        try:
            return await preflight(KitaruApi(self._kitaru, credential), config, account, self._kitaru_url,
                                   self._agent_images)
        except KitaruTransient:
            raise StepUnavailable from None

    async def submit_pending(self, owner: str, loop_id: str, experiment: int, credential: Credential) -> None:
        await self._locked(owner, loop_id, credential, lambda step: step.submit_pending(experiment))

    async def advance(self, owner: str, loop_id: str, credential: Credential, *, start_next: bool = True) -> None:
        await self._locked(owner, loop_id, credential, lambda step: step.advance(start_next=start_next))

    async def refresh(self, owner: str, loop_id: str, credential: Credential) -> None:
        await self._locked(owner, loop_id, credential, lambda step: step.refresh())

    async def expire_waiting(self, owner: str, loop_id: str, credential: Credential) -> str | None:
        return await self._locked(owner, loop_id, credential, lambda step: step.expire_waiting())

    async def cancel(self, owner: str, loop_id: str, credential: Credential) -> None:
        await self._locked(owner, loop_id, credential, lambda step: step.cancel())

    async def delete_workers(self, owner: str, loop_id: str, credential: Credential) -> None:
        if self._executor == "fargate":
            await self._locked(owner, loop_id, credential, lambda step: step.delete_leftover_workers())

    async def _locked(self, owner: str, loop_id: str, credential: Credential,
                      action: Callable[[_Step], Awaitable[T]]) -> T | None:
        # A second call does not wait. A status call shows the stored state, and a start, change or
        # cancel answers 503 because its Run is not confirmed yet.
        lock = await to_thread(self._store.lock_loop, loop_id)
        if lock is None:
            return
        try:
            api = KitaruApi(self._kitaru, credential)
            step = _Step(self._store, api, KitaruExecutor(api), owner, loop_id, self._clock(),
                         loop_task_lifecycle=self._loop_task_lifecycle,
                         loop_task_workers=self._executor == "fargate")
            try:
                return await action(step)
            except LoopTaskUnavailable as error:
                if error.terminal or error.run_limit:
                    has_run = await step.interrupt_task_run(str(error))
                    if error.terminal or not has_run:
                        await step.end("error", str(error))
                    elif await step.load():
                        decision = step.decide()
                        if decision["action"].startswith("stop_"):
                            await step.end(decision["action"], decision.get("reason"), decision.get("experiment"))
                        else:
                            await step.loop_task_lifecycle.stop(step.loop_id)
                            await step.delete_workers()
            except KitaruTransient:
                raise StepUnavailable from None
            except ExecutionFailed as error:
                await step.end("error", str(error))
            except KitaruRejected as error:
                await step.end("error", f"Kitaru refused a request of the Loop ({error.describe()})")
        finally:
            await to_thread(lock.release)
        return None


class _Step:
    """One locked call on one Loop. `loop` is reloaded from the store after each write."""

    def __init__(self, store: Store, api: KitaruApi, executor: KitaruExecutor, owner: str, loop_id: str, now: datetime,
                 *, loop_task_lifecycle: LoopTaskLifecycle, loop_task_workers: bool = False):
        self.store, self.api, self.executor = store, api, executor
        self.owner, self.loop_id, self.now = owner, loop_id, now
        self.loop_task_lifecycle = loop_task_lifecycle
        # True when a Loop task runs the Runs, so each job of a Run needs a worker from the backend.
        self.loop_task_workers = loop_task_workers
        self.loop: dict = {}

    async def load(self) -> bool:
        """Read the Loop. True while it is running."""
        loop = await to_thread(self.store.get_loop, self.owner, self.loop_id)
        self.loop = loop or {}
        return bool(loop) and loop["status"] == "running"

    @property
    def config(self) -> dict:
        return self.loop["config"]

    def state(self) -> dict:
        return rules_state(self.loop)

    def decide(self) -> dict:
        return loop_rules.decide(self.config, self.state(), self.now, self.loop["waiting_since"])

    # The four operations.

    async def submit_pending(self, number: int) -> None:
        if await self.load():
            await self.submit(number)

    async def refresh(self) -> None:
        """Record a finished Run and apply an end state. It starts no Run. For a Run that is not finished,
        it stores the Provisional results."""
        if self.loop_task_workers and await self.load():
            run = self.loop["experiments"][-1]["runs"][-1]
            if run.get("interruption_reason"):
                tasks = await to_thread(self.store.list_loop_tasks, self.loop_id)
                if tasks and tasks[-1].get("secret_retained"):
                    return
        await self.settle()

    async def expire_waiting(self) -> str | None:
        if not await self.load():
            return None
        decision = self.decide()
        if decision["action"] == "stop_idle" and await self.end("stop_idle", decision["reason"]):
            return decision["reason"]
        return None

    async def settle(self) -> dict | None:
        """The part that a refresh and a drive share: collect a finished Run and apply an end state.

        Returns the decision that is left for a drive: `collect` while the Run is still open. Returns
        None when the Loop has nothing more to do now.
        """
        if not await self.load():
            return None
        decision = self.decide()
        collected = False
        if decision["action"] == "collect" and not self.loop["preflight"].get("control_baseline_error"):
            # Ask Kitaru one time. A Run that is still going is collected by a later call.
            collected = await self.collect()
            if collected:
                if not await self.load():
                    return None
                decision = self.decide()
        if reason := self.loop["preflight"].get("control_baseline_error"):
            await self.end("error", reason)
            return None
        if decision["action"].startswith("stop_"):
            await self.end(decision["action"], decision.get("reason"), decision.get("experiment"))
            return None
        # An ending Loop deletes workers in end(), after the task stop attempt.
        await self.delete_workers()
        return decision

    async def advance(self, *, start_next: bool) -> None:
        """Drive the Loop: do what a refresh does, then start the Run that the rules ask for."""
        if self.loop_task_workers or not start_next:
            if not await self.load():
                return
            if not start_next and self.loop["experiments"][0]["runs"][0]["result"] is not None:
                return
        if self.loop_task_workers:
            tasks = await to_thread(self.store.list_loop_tasks, self.loop_id)
            if reason := terminal_failure_reason(tasks):
                raise LoopTaskUnavailable(reason, terminal=True)
            run = self.loop["experiments"][-1]["runs"][-1]
            if tasks and tasks[-1].get("secret_retained") and run.get("interruption_reason"):
                raise LoopTaskUnavailable(run["interruption_reason"], run_limit=True)
        decision = await self.settle()
        if decision is None:
            return
        if decision["action"] == "collect":
            # An earlier drive can have failed before each job of the open Run had a worker.
            experiment = self.loop["experiments"][-1]
            run = experiment["runs"][-1]
            await self.loop_task_lifecycle.ensure_alive(
                self.loop, self.check_run_spec, before_submit=False, open_run=(experiment["number"], run["number"]),
            )
            await self.register_workers(experiment["number"], run)
        elif decision["action"] == "resume_start":
            await self.submit(decision["experiment"])
        elif start_next and decision["action"] in ("replay", "retry"):
            await self.next_run()

    async def delete_leftover_workers(self) -> None:
        """For a Loop that ended or that waits for a change: a worker that an earlier call could not delete."""
        await self.load()
        if self.loop:
            await self.delete_workers()

    async def cancel(self) -> None:
        if not await self.load():
            return
        experiment = self.loop["experiments"][-1]
        run = experiment["runs"][-1] if experiment["runs"] else None
        if run is not None and run["result"] is None:
            run_id = run["run_id"]
            if run_id is None and experiment["experiment_id"] is not None:
                # The submit may have started a run whose reply was lost. A cancel only looks: sending the
                # submit again could start a run that skipped the checks.
                try:
                    run_id = await self.executor.adopt(experiment["experiment_id"], self.run_spec(experiment, run),
                                                       self.known_run_ids())
                except AmbiguousRun:
                    # Never cancel a run that may be someone else's.
                    run_id = None
                last_sent = run["start_sent_at"] or run["submit_started_at"]
                if run_id is None and self.now - last_sent < START_SETTLES_WITHIN:
                    # A start that timed out, the first or a retry, can still create its run, so one empty
                    # look proves nothing. The Loop keeps running and the route asks the caller to try again.
                    return
                if run_id is not None:
                    await to_thread(self.store.record_run_id, self.owner, self.loop_id, experiment["number"],
                                    run["number"], run_id)
            if run_id is not None:
                try:
                    await self.executor.cancel(run_id)
                except KitaruRejected:
                    if self.loop_task_workers:
                        raise StepUnavailable from None
                    raise
        await self.end("cancelled", None)

    # Starting Runs.

    async def next_run(self) -> None:
        experiment = self.loop["experiments"][-1]
        estimate = loop_rules.estimate_run(self.state(), experiment["override"])
        if not await self.fits_budget(estimate):
            return
        number = experiment["runs"][-1]["number"] + 1
        plan = RunPlan(estimate, self.config["cohort_version_id"], self.loop["preflight"]["agent_version_id"], self.now)
        # The Run row comes first. It is the record of the submit if the reply is lost.
        if await to_thread(self.store.add_run, self.owner, self.loop_id, experiment["number"], number, plan) and await self.load():
            await self.submit(experiment["number"])

    async def submit(self, number: int) -> None:
        experiment = self.loop["experiments"][number]
        run = experiment["runs"][-1]
        if run["run_id"] is not None or run["result"] is not None:
            return
        if not await self.fits_budget(loop_rules.dollars(run["estimated_cost_usd"])):
            return
        agent_version = await self.check_run_spec()
        attempt = await self.loop_task_lifecycle.ensure_alive(
            self.loop, agent_version, before_submit=True,
            open_run=(number, run["number"]) if run["start_sent_at"] is not None else None,
        )
        experiment_id = await self.executor.ensure_experiment(self.experiment_spec(experiment))
        await to_thread(self.store.record_experiment_id, self.owner, self.loop_id, number, experiment_id)
        # A cancel waits for this request to settle, so record it before it can be sent.
        if not await to_thread(self.store.record_start_sent, self.owner, self.loop_id, number, run["number"], self.now,
                               task_attempt=attempt if type(attempt) is int else None):
            raise StepUnavailable
        run_id = await self.executor.submit(experiment_id, self.run_spec(experiment, run), self.known_run_ids(), self.now)
        if await to_thread(self.store.record_run_id, self.owner, self.loop_id, number, run["number"], run_id):
            await self.register_workers(number, run | {"run_id": run_id})

    # The workers of a Run. Only a drive registers them.

    async def register_workers(self, experiment: int, run: dict) -> None:
        """Register one worker for each job of the open Run that has none, and store each one at once.

        A failure leaves the workers that are stored, and the next drive registers the others. A worker
        that Kitaru registered and that the store did not get stays in Kitaru with a token that nobody
        holds. It claims nothing (a known limit).
        """
        if not self.loop_task_workers:
            return
        run_key = (self.owner, self.loop_id, experiment, run["number"])
        with_worker = {worker["job_id"] for worker in await to_thread(self.store.run_workers, *run_key)}
        # Kitaru makes one job for each session of the cohort version, so this Run has each worker.
        if len(with_worker) >= len(self.loop["preflight"]["members"]):
            return
        try:
            jobs = await self.api.list_run_jobs(run["run_id"])
        except KitaruNotFound:
            # The run is gone. The next call records the Run as incomplete.
            return
        for job in jobs:
            if job["id"] in with_worker:
                continue
            registered = await self.api.register_worker(f"evalve-{self.loop_id}-job-{job['id']}", job["id"])
            worker = RunWorker(job["id"], registered["worker"]["id"], registered["token"],
                               datetime.fromisoformat(registered["token_expires_at"]))
            if not await to_thread(self.store.add_run_worker, *run_key, worker):
                # The Loop ended or the Run was collected, so the Run needs no worker.
                return

    async def delete_workers(self) -> None:
        """Delete from Kitaru each worker that no Run needs. A failure never fails the call.

        The row of a worker that Kitaru could not delete stays, and each later call tries again.
        """
        if not self.loop_task_workers:
            return
        for worker in await to_thread(self.store.workers_to_delete, self.owner, self.loop_id):
            try:
                await self.api.delete_worker(worker["worker_id"])
            except KitaruNotFound:
                # The worker is already gone.
                pass
            except KitaruTransient:
                logger.warning("Kitaru could not delete the workers of Loop %s now.", self.loop_id)
                return
            except KitaruRejected as error:
                logger.warning("Kitaru refused to delete a worker of Loop %s (HTTP %d).", self.loop_id, error.status)
                continue
            await to_thread(self.store.record_worker_deleted, self.owner, self.loop_id, worker["experiment_number"],
                            worker["run_number"], worker["job_id"], self.now)

    async def stop_open_run(self) -> None:
        """Cancel the Run that an ending Loop leaves open. No worker claims its tasks after the end,
        and a pending task has no timeout in Kitaru.

        A temporary error stops the call before the Loop ends. The Loop stays running, so a later call
        comes to the same end and cancels again. Nothing after the end would try the cancel again.
        """
        if not self.loop_task_workers:
            return
        runs = self.loop["experiments"][-1]["runs"]
        if not runs or runs[-1]["run_id"] is None or runs[-1]["result"] is not None:
            return
        try:
            await self.executor.cancel(runs[-1]["run_id"])
        except (KitaruTransient, KitaruRejected):
            raise StepUnavailable from None

    def past_deadline(self, run: dict) -> bool:
        return self.loop_task_workers and run["deadline_at"] is not None and self.now > run["deadline_at"]

    async def fits_budget(self, estimate) -> bool:
        decision = loop_rules.decide(self.config, self.state())
        plan = loop_rules.plan_submission(self.config, self.state(), decision, estimate)
        if "budget_stop" in plan:
            await self.end("stop_budget", plan["budget_stop"])
            return False
        return True

    async def check_run_spec(self) -> dict:
        checked = self.loop["preflight"]
        try:
            version = await self.api.get_agent_version(checked["agent_version_id"])
        except KitaruNotFound:
            raise ExecutionFailed("The agent version of the Loop no longer exists in Kitaru.") from None
        if run_spec_hash(version) != checked["run_spec_hash"]:
            raise ExecutionFailed("The agent version's run spec changed after the Loop started.")
        return version

    def experiment_spec(self, experiment: dict) -> ExperimentSpec:
        state = self.state()
        return ExperimentSpec(
            name=experiment["name"], idempotency_key=experiment["name"], agent_id=self.loop["agent_id"],
            description=loop_rules.description(self.config, experiment),
            override=(experiment["override"] if experiment.get("base_experiment") is not None
                      else loop_rules.candidate_overrides(state, experiment["override"])),
            tool_policy=self.config["tool_policy"], evaluators=self.loop["preflight"]["evaluator_specs"],
            experiment_id=experiment["experiment_id"],
        )

    @staticmethod
    def run_spec(experiment: dict, run: dict) -> RunSpec:
        return RunSpec(f"{experiment['name']}-run-{run['number']}", run["cohort_version_id"], run["agent_version_id"],
                       run["submit_started_at"])

    def known_run_ids(self) -> set[str]:
        return {run["run_id"] for experiment in self.loop["experiments"] for run in experiment["runs"] if run["run_id"]}

    # Collecting a finished Run.

    async def collect(self) -> bool:
        """Score the Run in flight if it ended, or if its deadline is past. False while it is still open:
        then the call only reads and stores the Provisional results of the Run (`read_provisional`).

        The order matters: recover model costs, score, do the `worker_id` check, store the result and erase the worker
        tokens, then delete the workers. Kitaru sets the `worker_id` of a task to null when its worker
        is deleted. A check that Kitaru cannot answer stops the call before the result is stored, so the
        next call collects the Run again.
        """
        experiment = self.loop["experiments"][-1]
        run = experiment["runs"][-1]
        state = self.state()
        interruption = run.get("interruption_reason")
        try:
            kitaru_run = await self.executor.poll(run["run_id"])
            stopped_at_deadline = False
            if kitaru_run["status"] not in TERMINAL_RUN_STATUSES:
                if interruption is None and not self.past_deadline(run):
                    await self.read_provisional(experiment, run, state, kitaru_run)
                    return False
                # A pending task has no timeout in Kitaru, so only the backend ends such a Run.
                try:
                    await self.executor.cancel(run["run_id"])
                except KitaruRejected:
                    raise StepUnavailable from None
                # The run can have finished before the cancel. Then it gets its score. If not, the
                # cancel is the cause, also while Kitaru still shows the run as running.
                kitaru_run = await self.executor.poll(run["run_id"])
                stopped_at_deadline = kitaru_run["status"] not in FINISHED_RUN_STATUSES
            evidence = await self.executor.fetch_results(run["run_id"])
        except RunGone:
            # A recorded run that is gone is an incomplete Run. It counts toward two in a row.
            result = self.missing_result(run)
        else:
            filled_costs = {}
            for session_id, session in evidence.sessions.items():
                if session.get("cost") is not None:
                    continue
                try:
                    nodes = await self.api.list_llm_call_nodes(session_id)
                except KitaruRejected:
                    continue
                filled_costs[session_id] = fill_session_cost(session, nodes)
            task_ids = {task_id for row in evidence.evaluations if (task_id := _task_uuid(row.get("task_id"))) is not None}
            reports = await to_thread(self.store.judge_usage_for_tasks, task_ids)
            reported_task_ids = {task_id for task_id, _ in reports}
            attempts = await self.api.evaluator_attempts(reported_task_ids)
            judge_recorded, judge_estimate, unknown_judges, judge_evaluated, matched_tasks, judge_cost_incomplete = _run_judge_cost(
                evidence, state, reports, attempts,
            )
            matched_ids = {str(task_id) for task_id in matched_tasks}
            matched_reports_missing = (reported_task_ids & matched_ids) - attempts.keys()
            if matched_reports_missing:
                logger.warning("Kitaru could not confirm all Judge task attempts. Using estimates for unconfirmed tasks.")
            result = loop_rules.score_run(state, kitaru_run, evidence.replays, evidence.evaluations, evidence.sessions,
                                          filled_costs, judge_recorded=judge_recorded, judge_estimate=judge_estimate,
                                          unknown_judges=unknown_judges, judge_evaluated=judge_evaluated)
            result["cost_incomplete"] |= judge_cost_incomplete or bool(matched_reports_missing)
            skipped_report_ids = reported_task_ids - matched_ids
            # Kitaru creates evaluator tasks only after a Replay has a result session.
            missing_verdict = result["outcome"] == "incomplete" and any(
                row["result_session_id"] and any(item["id"] is None for item in row["evaluations"].values())
                for row in result["rows"]
            )
            if skipped_report_ids or missing_verdict:
                extra_recorded, extra_estimated, extra_unknown, extra_evaluated, incomplete = await self.unmatched_judge_cost(
                    run["run_id"], matched_tasks, skipped_report_ids, state, evidence,
                )
                result["cost_incomplete"] |= incomplete
                for field, extra in (
                    ("judge_recorded_usd", extra_recorded), ("recorded_cost_usd", extra_recorded),
                    ("judge_estimate_usd", extra_estimated), ("cost_usd", extra_recorded + extra_estimated),
                ):
                    result[field] = str(loop_rules.dollars(result[field]) + extra)
                result["judge_cost_unknown"] = sorted(set(result["judge_cost_unknown"]) | extra_unknown)
                result["judge_evaluated"] = sorted(set(result["judge_evaluated"]) | extra_evaluated)
            if stopped_at_deadline:
                # The run is not completed, so the score is already `incomplete`.
                result["run_error"] = interruption or self.deadline_reason(run)
        # Only scored Runs need the worker-ownership check. Incomplete Runs still need claim accounting.
        if self.loop_task_workers and result["outcome"] == "complete":
            foreign = await self.foreign_tasks(experiment["number"], run)
            if foreign is None:
                # The missing Run cannot supply a trusted score. Its costs were collected before this check.
                costs = {field: result[field] for field in (
                    "costs", "kitaru_cost_usd", "repriced_cost_usd", "recorded_cost_usd", "cost_usd",
                    "judge_recorded_usd", "judge_estimate_usd", "judge_cost_unknown", "judge_evaluated",
                )}
                result = self.missing_result(run) | costs
            elif foreign:
                result |= {"outcome": "incomplete", "run_error": FOREIGN_TASKS_REASON.format(count=foreign),
                           "foreign_tasks": foreign}
        if self.loop_task_workers and result["outcome"] == "incomplete":
            if interruption:
                result["run_error"] = interruption
            result["claimed_agent_tasks"] = (None if result["run_status"] == "missing"
                                             else await self.claimed_agent_tasks(run))
        after = copy.deepcopy(state)
        after["experiments"][-1]["runs"][-1]["result"] = result
        decision = loop_rules.decide(self.config, after)
        next_action = decision["action"]
        control_resolution = None
        if experiment["number"] == 0 and next_action not in {"stop_incomplete", "stop_no_evaluator"}:
            control_finished = next_action not in {"replay", "retry"}
            if not control_finished:
                estimate = loop_rules.estimate_run(after, experiment["override"])
                control_finished = "budget_stop" in loop_rules.plan_submission(self.config, after, decision, estimate)
            if control_finished:
                control_resolution = await self.control_baseline(experiment, result)
                if "control_baseline_error" in control_resolution:
                    next_action = "collect"
        # Keep an explicit total only when it includes costs beyond the recorded model spend.
        if result.get("cost_usd") == result["recorded_cost_usd"]:
            result.pop("cost_usd")
        # The unused evaluators are recorded with the result of each Control Run, so a Loop that ends here still
        # reports them. They leave the settings only before the next Experiment is created in Kitaru.
        return await to_thread(self.store.collect_run, self.owner, self.loop_id, experiment["number"], run["number"],
                               result, self.now, needs_change=next_action == "needs_change",
                               unused_evaluators=loop_rules.unused_evaluators(after),
                               remove_unused=loop_rules.leaves_settings(next_action),
                               experiment_state=loop_rules.experiment_state(self.config, after, experiment["number"]),
                               control_resolution=control_resolution)

    async def read_provisional(self, experiment: dict, run: dict, state: dict, kitaru_run: dict) -> None:
        """Read what Kitaru has now for the open Run, and store its Provisional results (ADR 0014).

        An error of the read or of the rules never fails the call: nothing is written, so the stored value
        stays. No cost fill-in and no `worker_id` check run here, because a Provisional result decides nothing.
        """
        try:
            evidence = await self.executor.fetch_results(run["run_id"])
            sessions = loop_rules.provisional_sessions(state, kitaru_run, evidence.replays, evidence.evaluations,
                                                       evidence.sessions)
        except Exception as error:
            # Only the type of the error: its text can repeat what Kitaru returned.
            logger.warning("Could not read the Provisional results of Loop %s (%s).", self.loop_id, type(error).__name__)
            return
        await to_thread(self.store.record_provisional, self.owner, self.loop_id, experiment["number"], run["number"],
                        sessions)

    async def control_baseline(self, experiment: dict, result: dict) -> dict:
        rows = list(result["rows"])
        for run in experiment["runs"][:-1]:
            saved = await to_thread(self.store.get_run, self.owner, self.loop_id, experiment["number"], run["number"])
            rows.extend(saved["evidence"])
        session_ids = dict.fromkeys(row["result_session_id"] for row in rows if row["result_session_id"])
        if result["run_status"] == "missing" and not session_ids:
            # A budget stop can end Control before any Replay is available to resolve its baseline.
            return {}
        nodes = []
        for session_id in session_ids:
            nodes.extend(await self.api.list_session_nodes(session_id))
        try:
            prompt, model = resolve_control_baseline(
                nodes, control_prompt=self.config.get("control_prompt"), control_model=self.config.get("control_model"),
            )
        except ControlBaselineError as error:
            return {"control_baseline_error": str(error)}
        return {"control_prompt": prompt, "control_model": model, "control_baseline_resolved": True}

    async def interrupt_task_run(self, reason: str) -> bool:
        """Persist the cause before cancel/collect. False only when no Kitaru Run was submitted."""
        if not await self.load():
            return True
        experiment = self.loop["experiments"][-1]
        run = experiment["runs"][-1]
        if run["result"] is not None:
            return True
        if run["run_id"] is None and run["start_sent_at"] is None:
            return False
        if not await to_thread(self.store.record_run_interruption, self.owner, self.loop_id, experiment["number"],
                               run["number"], reason):
            raise StepUnavailable
        try:
            if run["run_id"] is None:
                # A lost submit reply is not proof that Kitaru has no Run to cancel.
                run_id = await self.executor.adopt(experiment["experiment_id"], self.run_spec(experiment, run),
                                                   self.known_run_ids())
                if run_id is None:
                    if self.now - run["start_sent_at"] < START_SETTLES_WITHIN:
                        raise StepUnavailable
                    return False
                if not await to_thread(self.store.record_run_id, self.owner, self.loop_id, experiment["number"],
                                       run["number"], run_id):
                    raise StepUnavailable
            await self.load()
            if not await self.collect():
                raise StepUnavailable
        except (KitaruTransient, KitaruRejected, AmbiguousRun):
            raise StepUnavailable from None
        await self.load()
        return True

    async def unmatched_judge_cost(
        self, run_id: str, matched_tasks: set[UUID], skipped_report_ids: set[str], state: dict, evidence: RunEvidence,
    ) -> tuple[Decimal, Decimal, set[str], set[str], bool]:
        """Charge reports from verified Run tasks outside the scored evaluations."""
        tasks, incomplete = await self.api.list_run_evaluator_tasks(run_id)
        unmatched = {
            task_id: task for task in tasks
            if (task_id := _task_uuid(task.get("id"))) is not None and task_id not in matched_tasks
        }
        reports = await to_thread(self.store.judge_usage_for_tasks, set(unmatched))
        recorded = estimated = Decimal(0)
        unknown, evaluated = set(), set()
        incomplete |= bool(skipped_report_ids - {str(task_id) for task_id in unmatched})
        specs = {spec["version_id"]: spec for spec in state["evaluators"]}
        result_ids = {replay.get("result_session_id") for replay in evidence.replays}
        for (task_id, attempt), calls in reports.items():
            task = unmatched[UUID(task_id)]
            if attempt > task["attempt"]:
                incomplete = True
                continue
            subtotal, unpriced = recorded_judge_cost(calls, task.get("updated"))
            recorded += subtotal
            version = task.get("plugin_version_id")
            spec = specs.get(version) if isinstance(version, str) else None
            if spec is not None:
                # A verified usage report identifies a Judge that ran even when it wrote no verdict.
                evaluated.add(loop_rules.evaluator_ref(spec))
            if calls and not unpriced:
                continue
            incomplete |= 0 < unpriced < len(calls)
            if spec is None:
                incomplete = True
                continue
            # Apply an evaluator's estimate only when Kitaru identifies its version and Replay.
            session = task.get("input_session_id")
            cost = (_estimate_judge(evidence.sessions.get(session, {}), state, spec, usage_reported=True)
                    if isinstance(session, str) and session in result_ids else None)
            if cost is None:
                incomplete = True
                unknown.add(loop_rules.evaluator_ref(spec))
            else:
                estimated += max(Decimal(0), cost - subtotal)
        if incomplete:
            logger.warning("Could not account for all unmatched Judge usage for Loop %s, Run %s.", self.loop_id, run_id)
        return recorded, estimated, unknown, evaluated, incomplete

    async def claimed_agent_tasks(self, run: dict) -> int | None:
        """Count tasks ever claimed, not current worker IDs, which a requeue can erase."""
        try:
            jobs = await self.api.list_run_jobs(run["run_id"])
            if len(jobs) != len(self.loop["preflight"]["members"]):
                return None
            job_ids = [job.get("id") if isinstance(job, dict) else None for job in jobs]
            if any(not isinstance(job_id, str) or not job_id for job_id in job_ids) or len(set(job_ids)) != len(job_ids):
                return None
            claimed = 0
            for job_id in job_ids:
                tasks = await self.api.list_tasks(job_id, kind="agent")
                if not tasks:
                    return None
                for task in tasks:
                    if not isinstance(task, dict) or task.get("kind") != "agent":
                        return None
                    attempt = task.get("attempt")
                    if type(attempt) is not int or attempt < 0:
                        return None
                    claimed += int(attempt > 0)
            return claimed
        except (KitaruTransient, KitaruRejected):
            # Unknown history never earns the zero-claim discount or blocks collection.
            return None

    async def foreign_tasks(self, experiment: int, run: dict) -> int | None:
        """The `worker_id` check: the number of tasks of the Run that a worker outside the Loop ran.

        The check reads each task with the kind `agent` or `evaluator` and the status `completed`. Such
        a task passes when its worker is the worker that the store holds for its job. The jobs come
        from Kitaru, because a job has no row when a registration stopped before its end. A task shows
        the worker of its last attempt only (an accepted limit). None when the run is gone.
        """
        rows = await to_thread(self.store.run_workers, self.owner, self.loop_id, experiment, run["number"])
        worker_of = {row["job_id"]: row["worker_id"] for row in rows}
        try:
            jobs = await self.api.list_run_jobs(run["run_id"])
        except KitaruNotFound:
            return None
        foreign = 0
        for job in jobs:
            for task in await self.api.list_tasks(job["id"]):
                if task["kind"] not in CHECKED_TASK_KINDS or task["status"] != "completed":
                    continue
                worker_id = task.get("worker_id")
                if not worker_id or worker_id != worker_of.get(job["id"]):
                    foreign += 1
        return foreign

    @staticmethod
    def deadline_reason(run: dict) -> str:
        minutes = round((run["deadline_at"] - (run["start_sent_at"] or run["submit_started_at"])).total_seconds() / 60)
        return f"The Run passed its deadline of {max(minutes, 1)} minutes."

    def missing_result(self, run: dict) -> dict:
        members = sorted(self.loop["preflight"]["members"])
        return {
            "run_id": run["run_id"], "run_status": "missing", "run_error": "The Kitaru run no longer exists.",
            "outcome": "incomplete", "passed": 0, "failed": 0, "unscored": len(members), "missing_session_ids": members,
            "kitaru_cost_usd": "0", "repriced_cost_usd": "0", "recorded_cost_usd": "0", "cost_usd": "0",
            # No `judge_evaluated`: nothing was priced, so the Preflight warning stays.
            "judge_estimate_usd": "0",
            "cost_incomplete": True, "rows": [],
        }

    # Ending.

    async def end(self, stop: str, reason: str | None, experiment: int | None = None) -> bool:
        ending = loop_rules.end_state(stop, experiment)
        # The store can hold a run ID that this call recorded after it read the Loop.
        if not await self.load():
            return False
        # cancel() already settled the Run, including a submit whose reply was lost.
        if stop != "cancelled":
            await self.stop_open_run()
        await self.loop_task_lifecycle.stop(self.loop_id)
        ended = await to_thread(self.store.transition, self.owner, self.loop_id, ("running",),
                                ending["status"], ending["outcome"], reason)
        if ended:
            await self.load()
            # No Run of an ended Loop is open, so each worker that is left goes.
            await self.delete_workers()
        return ended
