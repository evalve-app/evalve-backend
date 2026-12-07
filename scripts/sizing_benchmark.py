"""Run matched Loop sizing trials against an opted-in Evalve pilot."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from statistics import median
from typing import Literal
from urllib.parse import quote, urlsplit
from uuid import UUID, uuid4

import boto3
import httpx
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from pydantic import Field, field_validator, model_validator

from evalve_backend.loop_models import Input, LoopSettings, Money, Nonempty, PositiveCount, ProposeExperiment, TaskSizeInput
from evalve_backend.task_sizing import supports_fargate_size

Mode = Literal["single_run", "full_loop"]
Name = Nonempty
POLL_SECONDS = 5
CLEANUP_SECONDS = 180
US_EAST_1_PRICES = ("0.04048", "0.004445", "0.005")


class BenchmarkError(Exception):
    """The benchmark cannot continue safely."""


class Prices(Input):
    vcpu_hour: Money
    gib_hour: Money
    ipv4_hour: Money


class BenchmarkSetup(LoopSettings):
    name: Nonempty = "Sizing benchmark"
    agent_version: Nonempty

    @field_validator("agent_version")
    @classmethod
    def pinned_agent_version(cls, value: str) -> str:
        if not re.fullmatch(r"[^@]+@[1-9][0-9]*", value):
            raise ValueError("Pin the Agent version as name-or-id@version.")
        return value

    @field_validator("cohort_version_id")
    @classmethod
    def pinned_cohort_version(cls, value: str) -> str:
        return str(UUID(value))


class Arm(Input):
    name: Name = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$")
    task_size: TaskSizeInput
    trials: PositiveCount
    estimated_task_seconds: PositiveCount
    estimated_model_usd: Money

    @model_validator(mode="after")
    def valid_task_size(self) -> Arm:
        if not supports_fargate_size(self.task_size.cpu, self.task_size.memory):
            raise ValueError("Choose a supported Linux Fargate CPU and memory pair.")
        return self


class Workload(Input):
    name: Name = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$")
    baseline: Name
    loop: BenchmarkSetup
    arms: list[Arm] = Field(min_length=2)
    proposals: list[ProposeExperiment] = Field(default_factory=list)

    @model_validator(mode="after")
    def matched_arms(self) -> Workload:
        names = {arm.name for arm in self.arms}
        if len(names) != len(self.arms) or self.baseline not in names:
            raise ValueError("Arm names must be unique and include the named baseline.")
        if [proposal.experiment for proposal in self.proposals] != list(range(1, len(self.proposals) + 1)):
            raise ValueError("Number proposals consecutively starting at Experiment 1.")
        if self.loop.draft_pr or self.loop.allow_live_tools:
            raise ValueError("Benchmark Loops must disable draft PRs and live tools.")
        return self


class Plan(Input):
    mode: Mode
    region: Nonempty = "us-east-1"
    cluster: Nonempty = "evalve"
    prices: Prices | None = None
    workloads: list[Workload] = Field(min_length=1)

    @model_validator(mode="after")
    def valid_plan(self) -> Plan:
        if len({workload.name for workload in self.workloads}) != len(self.workloads):
            raise ValueError("Workload names must be unique.")
        if self.region != "us-east-1" and self.prices is None:
            raise ValueError("Supply AWS list prices for the selected region.")
        for workload in self.workloads:
            if self.mode == "full_loop" and (
                len(workload.arms) != 2 or workload.arms[0].trials != workload.arms[1].trials
            ):
                raise ValueError("A Full-Loop workload must have two arms with equal trial counts.")
        return self

    def list_prices(self) -> Prices:
        if self.prices is not None:
            return self.prices
        cpu, memory, address = map(Decimal, US_EAST_1_PRICES)
        return Prices(vcpu_hour=cpu, gib_hour=memory, ipv4_hour=address)


@dataclass(frozen=True)
class TrialSpec:
    workload: Workload
    arm: Arm
    number: int

    @property
    def label(self) -> str:
        return f"{self.workload.name}/{self.arm.name}/{self.number}"


def trial_order(plan: Plan):
    for workload in plan.workloads:
        for number in range(1, max(arm.trials for arm in workload.arms) + 1):
            arms = workload.arms if number % 2 else reversed(workload.arms)
            for arm in arms:
                if number <= arm.trials:
                    yield TrialSpec(workload, arm, number)


@dataclass(frozen=True)
class Infrastructure:
    fargate: Decimal = Decimal(0)
    ipv4: Decimal = Decimal(0)

    @property
    def total(self) -> Decimal:
        return self.fargate + self.ipv4

    def __add__(self, other: Infrastructure) -> Infrastructure:
        return Infrastructure(self.fargate + other.fargate, self.ipv4 + other.ipv4)


def task_cost(size: TaskSizeInput, prices: Prices, compute_seconds: float, ip_seconds: float) -> Infrastructure:
    cpu_rate = prices.vcpu_hour * size.cpu / 1024
    memory_rate = prices.gib_hour * size.memory / 1024
    return Infrastructure(
        (cpu_rate + memory_rate) * max(60, math.ceil(compute_seconds)) / 3600,
        prices.ipv4_hour * max(60, math.ceil(ip_seconds)) / 3600,
    )


def estimated_cost(trial: TrialSpec, prices: Prices) -> Decimal:
    arm = trial.arm
    return arm.estimated_model_usd + task_cost(
        arm.task_size, prices, arm.estimated_task_seconds, arm.estimated_task_seconds,
    ).total


def timestamp(value: str | datetime | None) -> datetime | None:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value


def duration(start: str | datetime | None, end: str | datetime | None) -> float | None:
    start, end = timestamp(start), timestamp(end)
    if start is None or end is None or start.tzinfo is None or end.tzinfo is None or end < start:
        return None
    return (end - start).total_seconds()


@dataclass
class RunMeasurement:
    experiment: int
    number: int
    status: str
    phases: dict[str, float | None]
    replays: dict[str, int]
    retries: int | None
    fully_scored: bool


@dataclass
class TaskMeasurement:
    attempt: int
    arn: str | None
    state: str
    compute_seconds: float | None
    ip_seconds: float | None
    cost: Infrastructure | None
    stopped: bool


@dataclass
class Trial:
    spec: TrialSpec
    loop_id: str | None = None
    seconds: float | None = None
    cleanup_seconds: float | None = None
    outcome: str | None = None
    runs: list[RunMeasurement] = field(default_factory=list)
    tasks: list[TaskMeasurement] = field(default_factory=list)
    retries: int = 0
    fully_scored: bool = False
    eligible: bool = False
    infrastructure: Infrastructure = field(default_factory=Infrastructure)
    model_recorded: Decimal | None = None
    model_accounted: Decimal = Decimal(0)
    model_estimated: bool = False
    cost_bounded: bool = False
    halt: bool = False
    note: str = ""

    @property
    def spend(self) -> Decimal:
        return self.infrastructure.total + self.model_accounted


class BenchmarkClient:
    def __init__(self, http: httpx.Client):
        self._http = http
        self._owner: str | None = None

    def request(self, method: str, path: str, **kwargs) -> dict:
        # The script retries reads and idempotent Start, proposal and cancel requests.
        for attempt in range(3):
            try:
                reply = self._http.request(method, path, **kwargs)
            except httpx.RequestError:
                reason = "the server did not answer"
            else:
                if reply.is_success:
                    try:
                        data = reply.json()
                    except ValueError:
                        data = None
                    if isinstance(data, dict):
                        return data
                    raise BenchmarkError(f"{method} {path} returned an invalid JSON response.")
                reason = f"HTTP {reply.status_code}"
                if reply.status_code not in (408, 429) and reply.status_code < 500:
                    raise BenchmarkError(f"{method} {path} returned {reason}.")
            if attempt < 2:
                time.sleep(2 ** attempt)
        raise BenchmarkError(f"{method} {path} failed after three tries ({reason}).")

    def start(self, trial: TrialSpec, name: str, key: str) -> dict:
        body = trial.workload.loop.model_dump(mode="json", exclude_none=True)
        body.update(name=name, task_size=trial.arm.task_size.model_dump())
        return self.request("POST", "/evalve/v1/loops", json=body, headers={"Idempotency-Key": key})

    def status(self, loop_id: str, mode: str) -> dict:
        return self.request("GET", f"/evalve/v1/loops/{quote(loop_id, safe='')}", params={"benchmark": mode})

    def propose(self, loop_id: str, proposal: ProposeExperiment) -> None:
        self.request("POST", f"/evalve/v1/loops/{quote(loop_id, safe='')}/experiments",
                     json=proposal.model_dump(mode="json", exclude_none=True))

    def cancel(self, loop_id: str) -> dict:
        return self.request("POST", f"/evalve/v1/loops/{quote(loop_id, safe='')}/cancel")

    def find(self, name: str) -> str | None:
        if self._owner is None:
            self._owner = self.request("GET", "/evalve/v1/me")["id"]
        for loop in self.pages("/evalve/v1/loops", owner_account_id=self._owner, limit=100):
            if loop["name"] == name:
                return loop["loop_id"]
        return None

    def pages(self, path: str, **params):
        seen = set()
        while True:
            page = self.request("GET", path, params=params)
            yield from page["items"]
            cursor = page.get("next_cursor")
            if not cursor:
                return
            if cursor in seen:
                raise BenchmarkError("The server repeated a page cursor.")
            seen.add(cursor)
            params["cursor"] = cursor

    def run_evidence(self, run_id: str) -> tuple[dict, list[dict]]:
        root = f"/api/v1/experiment-runs/{quote(run_id, safe='')}"
        run = self.request("GET", root)
        jobs = [job["id"] for job in self.pages(f"{root}/jobs", size=100)]
        tasks = []
        for offset in range(0, len(jobs), 25):
            filters = {"field": "job_id", "op": "in", "value": jobs[offset:offset + 25]}
            tasks.extend(self.pages("/api/v1/tasks", size=100, filter=json.dumps(filters)))
        return run, tasks


def execution_window(tasks: list[dict], kind: str) -> float | None:
    selected = [task for task in tasks if task["kind"] == kind]
    starts = [timestamp(task.get("started_at")) for task in selected]
    ends = [timestamp(task.get("ended_at")) for task in selected]
    if not selected or None in starts or None in ends:
        return None
    return duration(min(start for start in starts if start is not None),
                    max(end for end in ends if end is not None))


def run_measurement(client: BenchmarkClient, experiment: int, run: dict) -> RunMeasurement:
    result = run.get("result") or {}
    fully_scored = (
        result.get("outcome") == "complete" and result.get("unscored") == 0
        and not result.get("missing_session_ids")
        and bool(result.get("sessions"))
        and all(item["result"] in ("pass", "fail", "not_counted") for item in result["sessions"])
    )
    kitaru, tasks = {}, []
    if run.get("run_id"):
        try:
            kitaru, tasks = client.run_evidence(run["run_id"])
        except BenchmarkError:
            # The stored scores and costs remain valid if timing evidence is unavailable.
            pass
    run_created = kitaru.get("created")
    phases = {
        "submission": duration(run.get("submit_started_at"), run_created),
        "queueing": duration(run_created, kitaru.get("started_at")),
        "replay": execution_window(tasks, "agent"),
        "evaluation": execution_window(tasks, "evaluator"),
        "collection": duration(kitaru.get("ended_at"), run.get("collected_at")),
    }
    progress = kitaru.get("progress") or {}
    replays = {name: progress[name] for name in ("total", "completed", "failed", "canceled") if name in progress}
    retries = sum(max(0, task["attempt"] - 1) for task in tasks) if tasks else None
    return RunMeasurement(experiment, run["number"], result.get("outcome", "uncollected"),
                          phases, replays, retries, fully_scored)


class TaskTracker:
    def __init__(self, ecs, cluster: str):
        self._ecs = ecs
        self._cluster = cluster
        self.attempts: dict[int, dict] = {}
        self._seen: dict[str, dict] = {}

    def capture(self, loop: dict) -> None:
        attempts = loop.get("benchmark_task_attempts")
        if attempts is None:
            raise BenchmarkError("The backend did not return benchmark task attempts.")
        self.attempts.update((item["attempt"], item) for item in attempts)
        self.refresh()

    def refresh(self) -> None:
        pending = sorted({item["task_arn"] for item in self.attempts.values() if item["task_arn"]
                          and not self._seen.get(item["task_arn"], {}).get("stoppedAt")})
        for offset in range(0, len(pending), 100):
            chunk = pending[offset:offset + 100]
            response = self._ecs.describe_tasks(cluster=self._cluster, tasks=chunk)
            for task in response["tasks"]:
                self._seen[task["taskArn"]] = task

    def wait_stopped(self, deadline: float) -> None:
        arns = [item["task_arn"] for item in self.attempts.values() if item["task_arn"]]
        while any(not self._seen.get(arn, {}).get("stoppedAt") for arn in arns) and time.monotonic() < deadline:
            time.sleep(min(POLL_SECONDS, max(0, deadline - time.monotonic())))
            self.refresh()

    def measurements(self, size: TaskSizeInput, prices: Prices) -> list[TaskMeasurement]:
        measurements = []
        for number, attempt in sorted(self.attempts.items()):
            arn = attempt["task_arn"]
            task = self._seen.get(arn, {})
            stopped = task.get("stoppedAt")
            compute = duration(task.get("pullStartedAt"), stopped)
            ip = duration(task.get("createdAt"), stopped)
            cost = task_cost(size, prices, compute, ip) if compute is not None and ip is not None else None
            measurements.append(TaskMeasurement(number, arn, attempt["state"], compute, ip, cost, stopped is not None))
        return measurements


def first_control(loop: dict) -> dict | None:
    experiments = loop.get("experiments") or []
    if experiments and experiments[0]["number"] == 0 and experiments[0]["runs"]:
        return experiments[0]["runs"][0]
    return None


def reached_end(loop: dict, mode: Mode) -> bool:
    first = first_control(loop)
    return loop["status"] != "running" or (mode == "single_run" and first is not None and first.get("result") is not None)


def run_trial(spec: TrialSpec, plan: Plan, client: BenchmarkClient, ecs, timeout: int) -> Trial:
    trial = Trial(spec)
    tasks = TaskTracker(ecs, plan.cluster)
    key = uuid4().hex
    name = f"sizing-{spec.workload.name}-{spec.arm.name}-{spec.number}-{key[:12]}"
    loop = None
    terminal = None
    proposals = {item.experiment: item for item in spec.workload.proposals}
    proposed = set()
    started = time.monotonic()
    deadline = started + timeout
    cleanup_ok = False
    started_cleanly = False
    try:
        loop = client.start(spec, name, key)
        trial.loop_id = loop["loop_id"]
        expected = spec.arm.task_size.model_dump() | {"reason": "override"}
        if loop.get("task_size") != expected:
            raise BenchmarkError("The backend did not store the requested Task size.")
        started_cleanly = True
        while not reached_end(loop, plan.mode):
            if plan.mode == "full_loop" and (loop.get("next") or {}).get("action") == "needs_change":
                number = loop["next"]["experiment"]
                if number not in proposals:
                    trial.note = f"The plan did not supply Experiment {number}."
                    break
                if number not in proposed:
                    client.propose(trial.loop_id, proposals[number])
                    proposed.add(number)
            if time.monotonic() >= deadline:
                raise BenchmarkError(f"Trial timed out after {timeout} seconds.")
            loop = client.status(trial.loop_id, plan.mode)
            if reached_end(loop, plan.mode):
                break
            tasks.capture(loop)
            time.sleep(min(POLL_SECONDS, max(0, deadline - time.monotonic())))
        if reached_end(loop, plan.mode):
            trial.seconds = time.monotonic() - started
            terminal = loop
    except (BenchmarkError, BotoCoreError, ClientError, KeyboardInterrupt) as error:
        trial.note = str(error) if isinstance(error, BenchmarkError) else type(error).__name__
        trial.halt = True
    finally:
        cleanup_started = time.monotonic()
        try:
            if trial.loop_id is None:
                trial.loop_id = client.find(name)
            if trial.loop_id is not None:
                if loop is None or loop["status"] == "running":
                    loop = client.cancel(trial.loop_id)
                # Observe avoids launching more work on cleanup or collecting evidence.
                observed = client.status(trial.loop_id, "observe")
                if observed["status"] == "running":
                    raise BenchmarkError("The backend did not confirm Loop cancellation.")
                loop = observed
                tasks.capture(loop)
                tasks.wait_stopped(cleanup_started + CLEANUP_SECONDS)
                cleanup_ok = True
        except (BenchmarkError, BotoCoreError, ClientError, KeyboardInterrupt) as error:
            note = str(error) if isinstance(error, BenchmarkError) else type(error).__name__
            trial.note = f"{trial.note} Cleanup: {note}".strip()
            trial.halt = True
        trial.cleanup_seconds = time.monotonic() - cleanup_started

    trial.tasks = tasks.measurements(spec.arm.task_size, plan.list_prices())
    trial.cost_bounded = cleanup_ok and bool(trial.tasks) and all(item.cost is not None for item in trial.tasks)
    for task in trial.tasks:
        if task.cost is not None:
            trial.infrastructure += task.cost
    if not trial.cost_bounded:
        trial.halt = True
        trial.note = f"{trial.note} The trial's total spend could not be bounded.".strip()
    if loop is not None:
        spend = loop["spend"]
        trial.model_recorded = Decimal(spend["recorded_usd"])
        trial.model_accounted = max(trial.model_recorded, Decimal(spend["accounted_usd"]))
        trial.model_estimated = trial.model_accounted > trial.model_recorded
        trial.outcome = (terminal or loop)["outcome"]
        for experiment in loop["experiments"]:
            previous_incomplete = False
            for run in experiment["runs"]:
                result = run.get("result") or {}
                if previous_incomplete:
                    trial.retries += 1
                previous_incomplete = result.get("outcome") == "incomplete"
                trial.model_estimated |= result.get("cost_incomplete", False) or not result
                if not result:
                    trial.cost_bounded = False
                    trial.halt = True
                    trial.note = f"{trial.note} Model spend for an uncollected Run is unknown.".strip()
                try:
                    trial.runs.append(run_measurement(client, experiment["number"], run))
                except KeyboardInterrupt:
                    trial.halt = True
                    trial.note = f"{trial.note} Interrupted while reading Run evidence.".strip()
                    break
    trial.fully_scored = bool(trial.runs) and all(run.fully_scored for run in trial.runs)
    expected_end = (plan.mode == "single_run" and terminal is not None and len(trial.runs) == 1
                    or plan.mode == "full_loop" and terminal is not None
                    and terminal["status"] == "completed" and trial.outcome != "budget_reached")
    trial.eligible = bool(started_cleanly and expected_end and trial.fully_scored and trial.cost_bounded and not trial.note)
    return trial


@dataclass
class Results:
    trials: list[Trial] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)

    @property
    def spend(self) -> Decimal:
        return sum((trial.spend for trial in self.trials), Decimal(0))

    @property
    def halted(self) -> bool:
        return any(trial.halt for trial in self.trials)


def execute(plan: Plan, client: BenchmarkClient, ecs, max_spend: Decimal, timeout: int) -> Results:
    results = Results()
    prices = plan.list_prices()
    for spec in trial_order(plan):
        remaining = max_spend - results.spend
        forecast = estimated_cost(spec, prices)
        if results.halted:
            results.skipped.append((spec.label, "Stopped after a trial that could not be measured or cleaned up reliably."))
        elif remaining <= 0:
            results.skipped.append((spec.label, "Spend cap reached."))
        elif forecast > remaining:
            results.skipped.append((spec.label, f"Estimated {money(forecast)} exceeds the remaining {money(remaining)}."))
        else:
            results.trials.append(run_trial(spec, plan, client, ecs, timeout))
    return results


def promotion(baseline: list[Trial], candidate: list[Trial], counts: tuple[int, int]) -> str:
    if (len(baseline), len(candidate)) != counts or not all(trial.eligible for trial in baseline + candidate):
        return "Ineligible — planned, fully scored trials with bounded spend are required."
    baseline_time = median(trial.seconds for trial in baseline)
    candidate_time = median(trial.seconds for trial in candidate)
    baseline_cost = median(trial.infrastructure.total for trial in baseline)
    candidate_cost = median(trial.infrastructure.total for trial in candidate)
    if baseline_time <= 0:
        return "Ineligible — baseline time is unavailable."
    speedup = 1 - candidate_time / baseline_time
    delta = candidate_cost - baseline_cost
    passed = candidate_time <= baseline_time * 0.8 and delta <= Decimal("0.005")
    return f"{'Pass' if passed else 'Fail'} — {speedup:.1%} lower median time, {money(delta)} infrastructure cost difference."


def money(value: Decimal | None) -> str:
    return "unavailable" if value is None else f"${value:.6f}"


def seconds(value: float | None) -> str:
    return "unavailable" if value is None else f"{value:.2f}s"


def dry_run(plan: Plan, max_spend: Decimal) -> str:
    lines = ["# Loop sizing benchmark dry run", "", "| Launch order | Trial | Estimated total | Within cap |",
             "| --- | --- | ---: | --- |"]
    admitted = total = Decimal(0)
    for index, trial in enumerate(trial_order(plan), 1):
        estimate = estimated_cost(trial, plan.list_prices())
        total += estimate
        allowed = admitted < max_spend and admitted + estimate <= max_spend
        if allowed:
            admitted += estimate
        lines.append(f"| {index} | {trial.label} | {money(estimate)} | {'yes' if allowed else 'skip'} |")
    return "\n".join(lines + ["", f"Estimated planned spend {money(total)}. Estimated within cap {money(admitted)}."])


def report(plan: Plan, results: Results, max_spend: Decimal) -> str:
    prices = plan.list_prices()
    lines = ["# Loop sizing benchmark", "",
             f"Mode {plan.mode}. AWS region {plan.region}. Spend cap {money(max_spend)}.",
             f"Linux/x86 on-demand rates per hour are {money(prices.vcpu_hour)} per vCPU, "
             f"{money(prices.gib_hour)} per GiB, and {money(prices.ipv4_hour)} per public IPv4 address.",
             "Fargate uses pull-to-stop time. IPv4 uses creation-to-stop as an allocation estimate. "
             "Both use a 60-second minimum and whole billed seconds per attempt.",
             "Run phase windows may overlap. Unavailable values lack recorded evidence.",
             f"Spend accounted so far {money(results.spend)}"
             + (" (partial where costs are unbounded)." if results.halted else "."),
             "", "## Arm medians", "", "| Workload | Arm | Observed / planned | Start to final | Fargate + IPv4 | Model recorded |",
             "| --- | --- | ---: | ---: | ---: | ---: |"]
    for workload in plan.workloads:
        by_arm = {arm.name: [trial for trial in results.trials
                             if (trial.spec.workload.name, trial.spec.arm.name) == (workload.name, arm.name)]
                  for arm in workload.arms}
        for arm in workload.arms:
            trials = by_arm[arm.name]
            durations = [trial.seconds for trial in trials if trial.seconds is not None]
            costs = [trial.infrastructure.total for trial in trials if trial.cost_bounded]
            model = [trial.model_recorded for trial in trials if trial.model_recorded is not None]
            lines.append(f"| {workload.name} | {arm.name} | {len(trials)} / {arm.trials} | "
                         f"{seconds(median(durations) if durations else None)} | "
                         f"{money(median(costs) if costs else None)} | {money(median(model) if model else None)} |")
    lines.extend(("", "## Promotion", "",
                  "Requires at least 20% lower median time, at most $0.005 more median Fargate plus IPv4 cost, "
                  "and every planned trial fully scored."))
    for workload in plan.workloads:
        baseline = next(arm for arm in workload.arms if arm.name == workload.baseline)
        baseline_trials = [trial for trial in results.trials
                           if (trial.spec.workload.name, trial.spec.arm.name) == (workload.name, baseline.name)]
        for arm in workload.arms:
            if arm is not baseline:
                candidate = [trial for trial in results.trials
                             if (trial.spec.workload.name, trial.spec.arm.name) == (workload.name, arm.name)]
                decision = promotion(baseline_trials, candidate, (baseline.trials, arm.trials))
                lines.append(f"- **{workload.name} · {arm.name} vs {baseline.name}** — {decision}")
    for trial in results.trials:
        lines.extend(("", f"## {trial.spec.label}", "",
                      f"- Loop ID: {trial.loop_id or 'unavailable'}. Outcome: {trial.outcome or 'unavailable'}.",
                      f"- Start to final: {seconds(trial.seconds)}. Cleanup: {seconds(trial.cleanup_seconds)}.",
                      f"- Fully scored: {'yes' if trial.fully_scored else 'no'}. "
                      f"Run retries: {trial.retries}. Loop task attempts: {len(trial.tasks)}.",
                      f"- Measured Fargate: {money(trial.infrastructure.fargate)}. "
                      f"Estimated IPv4: {money(trial.infrastructure.ipv4)}.",
                      f"- Recorded model spend: {money(trial.model_recorded)}. "
                      f"Model spend used for cap: {money(trial.model_accounted)}"
                      + (" (budget-accounted estimate)." if trial.model_estimated else ".")))
        if trial.note:
            lines.append(f"- {trial.note}")
        for task in trial.tasks:
            stop = "stopped" if task.stopped else "stop unconfirmed"
            lines.append(f"- Task attempt {task.attempt} ({task.arn or 'ARN unavailable'}, {task.state}, {stop}): "
                         f"pull-to-stop {seconds(task.compute_seconds)}, creation-to-stop {seconds(task.ip_seconds)}.")
        for run in trial.runs:
            phases = ", ".join(f"{phase} {seconds(value)}" for phase, value in run.phases.items())
            replays = ", ".join(f"{key} {value}" for key, value in run.replays.items()) or "unavailable"
            lines.append(f"- Experiment {run.experiment}, Run {run.number} ({run.status}): "
                         f"{phases}. Replays: {replays}. Fully scored: {'yes' if run.fully_scored else 'no'}. "
                         f"Task retries: {run.retries if run.retries is not None else 'unavailable'}.")
    if results.skipped:
        lines.extend(("", "## Skipped trials", ""))
        lines.extend(f"- {label} — {reason}" for label, reason in results.skipped)
    return "\n".join(lines)


def server_origin(value: str) -> str:
    url = urlsplit(value)
    if (url.scheme != "https" or not url.hostname or url.username or url.password
            or url.path.rstrip("/") != "/evalve" or url.query or url.fragment):
        raise BenchmarkError("Use an HTTPS Evalve backend URL ending in /evalve.")
    return f"{url.scheme}://{url.netloc}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    parser.add_argument("--server", help="HTTPS Evalve backend URL ending in /evalve")
    parser.add_argument("--aws-profile", help="AWS profile with ecs:DescribeTasks access")
    parser.add_argument("--max-spend", type=Decimal, default=Decimal(100))
    parser.add_argument("--trial-timeout", type=int, default=3600, help="Trial timeout in seconds")
    parser.add_argument("--dry-run", action="store_true", help="Print the plan without any service calls")
    parser.add_argument("--output", type=Path, help="Write Markdown here instead of standard output")
    args = parser.parse_args()
    if not args.max_spend.is_finite() or args.max_spend < 0 or args.trial_timeout < 1:
        parser.error("--max-spend must be finite and non-negative and --trial-timeout must be positive.")
    exit_code = 0
    try:
        plan = Plan.model_validate_json(args.plan.read_text())
        if args.dry_run:
            markdown = dry_run(plan, args.max_spend)
        else:
            token = os.environ.get("KITARU_API_KEY")
            if not args.server or not token:
                raise BenchmarkError("Live trials require --server and KITARU_API_KEY.")
            origin = server_origin(args.server)
            session = boto3.Session(profile_name=args.aws_profile, region_name=plan.region)
            ecs = session.client("ecs", config=Config(connect_timeout=5, read_timeout=10,
                                                      retries={"mode": "standard", "total_max_attempts": 3}))
            with httpx.Client(base_url=origin, headers={"Authorization": f"Bearer {token}"},
                              timeout=20, follow_redirects=False, trust_env=False) as http:
                results = execute(plan, BenchmarkClient(http), ecs, args.max_spend, args.trial_timeout)
            markdown = report(plan, results, args.max_spend)
            exit_code = int(results.halted)
        if args.output:
            args.output.write_text(markdown + "\n")
        else:
            print(markdown)
    except (OSError, ValueError, BenchmarkError, BotoCoreError, ClientError) as error:
        print(f"Sizing benchmark: {error}", file=sys.stderr)
        return 1
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
