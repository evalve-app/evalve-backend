"""In-memory Store for API and Loop-step tests."""

import json
from dataclasses import asdict
import threading
from copy import deepcopy
from datetime import datetime, timezone
from itertools import count
from uuid import uuid4

from evalve_backend import loop_rules
from evalve_backend.store import (
    CATALOG_ATTEMPT_PRUNE_BATCH, CATALOG_ATTEMPT_RETENTION,
    REPLAY_CHUNK_CHARACTERS, LIVE_TASK_STATES, LoopStart, RunPlan, RunWorker, StartResult, Store, PollResult, dump_store_json, run_is_open,
    judge_calls_for_pricing, open_run_provisional, task_accepts,
    validate_task_end, validate_transition,
)


class _MemoryLock:
    def __init__(self, lock: threading.Lock):
        self._lock = lock

    def release(self) -> None:
        self._lock.release()


class MemoryStore(Store):
    """Test double with the same state shape and write guards. Writes happen one at a time."""

    def __init__(self):
        self._loops: dict[str, dict] = {}
        self._starts: dict[tuple[str, str], tuple[str, str]] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._draft_pr_write = threading.Lock()
        self._tasks: dict[str, list[dict]] = {}
        self._workers: dict[tuple[str, int, int], list[dict]] = {}
        self._catalog_lock = threading.Lock()
        self._catalog_attempts = {}
        self._catalog_numbers = count(1)
        self._catalogs = {}
        self._replay_chunks = {}
        self._replay_chunk_lock = threading.Lock()
        self._judge_usage = {}
        self._judge_usage_lock = threading.Lock()

    def record_judge_usage(self, task_id, attempt, calls):
        with self._judge_usage_lock:
            key = (task_id, attempt)
            if key in self._judge_usage:
                return "replayed" if self._judge_usage[key][0] == calls else "conflict"
            self._judge_usage[key] = (deepcopy(calls), datetime.now(timezone.utc))
            return "saved"

    def judge_usage_for_tasks(self, task_ids):
        with self._judge_usage_lock:
            return {(str(task_id), attempt): judge_calls_for_pricing(calls, reported_at)
                    for (task_id, attempt), (calls, reported_at) in self._judge_usage.items()
                    if task_id in task_ids}

    def begin_model_catalog_attempt(self, version_id, request_id, owner, run_spec_fingerprint,
                                    binding_revisions, started_at):
        with self._catalog_lock:
            cutoff = started_at - CATALOG_ATTEMPT_RETENTION
            current_numbers = {saved["number"] for saved in self._catalogs.values()}
            expired = sorted(
                (key for key, attempt in self._catalog_attempts.items()
                 if attempt["started_at"] <= cutoff and attempt["number"] not in current_numbers),
                key=lambda key: (self._catalog_attempts[key]["started_at"], self._catalog_attempts[key]["number"]),
            )
            for key in expired[:CATALOG_ATTEMPT_PRUNE_BATCH]:
                del self._catalog_attempts[key]
            attempt = self._catalog_attempts.setdefault((version_id, request_id), {
                "number": next(self._catalog_numbers), "request_id": request_id, "owner_account_id": owner,
                "run_spec_fingerprint": run_spec_fingerprint, "binding_revisions": deepcopy(binding_revisions),
                "started_at": started_at, "result_hash": None,
            })
            return deepcopy(attempt)

    def get_model_catalog_attempt(self, version_id, request_id):
        with self._catalog_lock:
            return deepcopy(self._catalog_attempts.get((version_id, request_id)))

    def get_model_catalog(self, version_id):
        with self._catalog_lock:
            return deepcopy(self._catalogs.get(version_id))

    def publish_model_catalog(self, version_id, request_id, attempt_number, result, result_hash, now):
        with self._catalog_lock:
            attempt = self._catalog_attempts.get((version_id, request_id))
            if attempt is None or attempt["number"] != attempt_number:
                return "missing"
            if attempt["result_hash"] is not None:
                return "replayed" if attempt["result_hash"] == result_hash else "conflict"
            if attempt["started_at"] <= now - CATALOG_ATTEMPT_RETENTION:
                return "missing"
            current = self._catalogs.get(version_id)
            if current is not None and current["number"] > attempt["number"]:
                return "superseded"
            attempt["result_hash"] = result_hash
            self._catalogs[version_id] = deepcopy(attempt) | {"result": deepcopy(result)}
            return "saved"

    def lock_loop(self, loop_id):
        with self._locks_guard:
            lock = self._locks.setdefault(loop_id, threading.Lock())
        return _MemoryLock(lock) if lock.acquire(blocking=False) else None

    def find_start(self, owner, key, request_hash, legacy_request_hash=None):
        existing = self._starts.get((owner, key))
        if existing is None:
            return None
        loop_id, saved_hash = existing
        if saved_hash not in (request_hash, legacy_request_hash):
            return StartResult("key_conflict")
        return StartResult("replayed", loop_id)

    def start_loop(self, start: LoopStart, first_run: RunPlan):
        existing = self.find_start(
            start.owner_account_id, start.idempotency_key, start.request_hash, start.legacy_request_hash
        )
        if existing is not None:
            return existing
        if any(loop["status"] == "running" and (loop["agent_id"], loop["slug"]) == (start.agent_id, start.slug)
               for loop in self._loops.values()):
            return StartResult("slug_conflict")
        loop_id = str(uuid4())
        now = datetime.now(timezone.utc)
        self._loops[loop_id] = {
            "loop_id": loop_id, "owner_account_id": start.owner_account_id,
            "name": start.name, "slug": start.slug, "agent_id": start.agent_id,
            "config": json.loads(dump_store_json(start.config)), "preflight": json.loads(dump_store_json(start.preflight)),
            "status": "running", "outcome": None, "reason": None, "pending_change": None, "waiting_since": None,
            "draft_pr": None,
            "task_size": asdict(start.task_size) if start.task_size is not None else None,
            "created_at": now, "updated_at": now,
            "experiments": [self._experiment(loop_id, 0, {}, "Unchanged control", first_run)],
        }
        self._starts[start.owner_account_id, start.idempotency_key] = loop_id, start.request_hash
        return StartResult("created", loop_id)

    @staticmethod
    def _experiment(loop_id, number, override, change, first_run):
        return {
            "number": number, "name": f"evalve-{loop_id}-exp-{number}", "override": json.loads(dump_store_json(override)),
            "change": change, "experiment_id": None, "state": "running", "runs": [MemoryStore._run(1, first_run)],
            "base_experiment": None, "base_rationale": None, "proposed_edit": None, "proposed_estimate_usd": None,
        }

    @staticmethod
    def _run(number, plan):
        return {
            "number": number, "estimated_cost_usd": plan.estimated_cost_usd,
            "cohort_version_id": plan.cohort_version_id, "agent_version_id": plan.agent_version_id,
            "submit_started_at": plan.submit_started_at, "start_sent_at": None, "run_id": None,
            "result": None, "evidence": None, "provisional": None, "collected_at": None, "deadline_at": None, "loop_task_start_attempt": None, "interruption_reason": None,
        }

    def _owned_loop(self, owner, loop_id):
        loop = self._loops.get(loop_id)
        return loop if loop and loop["owner_account_id"] == owner else None

    def _running_loop(self, owner, loop_id):
        loop = self._owned_loop(owner, loop_id)
        return loop if loop and loop["status"] == "running" else None

    @staticmethod
    def _find_experiment(loop, experiment):
        return next((item for item in loop["experiments"] if item["number"] == experiment), None) if loop else None

    @staticmethod
    def _find_run(experiment, run):
        return next((item for item in experiment["runs"] if item["number"] == run), None) if experiment else None

    def get_loop(self, owner, loop_id):
        loop = deepcopy(self._loops.get(loop_id) if owner is None else self._owned_loop(owner, loop_id))
        if loop:
            for experiment in loop["experiments"]:
                for run in experiment["runs"]:
                    del run["evidence"]
                    run["provisional"] = open_run_provisional(run, loop["status"])
        return loop

    def list_loops(self, owner, *, status=None, agent_id=None, limit=50, before=None):
        def order(loop):
            return loop["created_at"], loop["loop_id"]

        loops = sorted(self._loops.values(), key=order, reverse=True)
        return [self.get_loop(None, loop["loop_id"]) for loop in loops
                if (owner is None or loop["owner_account_id"] == owner) and (status is None or loop["status"] == status)
                and (agent_id is None or loop["agent_id"] == agent_id)
                and (before is None or order(loop) < before)][:limit]

    def get_run(self, owner, loop_id, experiment, run):
        loop = self._loops.get(loop_id) if owner is None else self._owned_loop(owner, loop_id)
        parent = self._find_experiment(loop, experiment)
        saved = self._find_run(parent, run)
        if saved is None:
            return None
        return deepcopy(saved) | {"loop_id": loop_id, "experiment_number": experiment,
                                  "provisional": open_run_provisional(saved, loop["status"])}

    def get_replay_chunk(self, key, offset):
        with self._replay_chunk_lock:
            cached = self._replay_chunks.get(key)
            if cached is None:
                return None
            runs = self._loops[key.loop_id]["experiments"][0]["runs"]
            control_run = max((run["number"] for run in runs if run["collected_at"] is not None), default=0)
            generation, revision, text = cached
            if generation != control_run:
                return None
            return {"revision": revision, "total_characters": len(text),
                    "text": text[offset:offset + REPLAY_CHUNK_CHARACTERS]}

    def save_replay_chunks(self, key, control_run, revision, text):
        with self._replay_chunk_lock:
            current = self._replay_chunks.get(key)
            if current is None or current[0] < control_run:
                self._replay_chunks[key] = (control_run, revision, text)

    def expire_waiting_loop(self, owner, loop_id, waiting_since, reason):
        loop = self._running_loop(owner, loop_id)
        if loop is None or loop["waiting_since"] != waiting_since:
            return False
        return self.transition(owner, loop_id, ("running",), *loop_rules.END_STATES["stop_idle"], reason)

    def record_draft_pr(self, owner, loop_id, record):
        # The check and the write are one step, as in the guarded UPDATE of PostgreSQL.
        with self._draft_pr_write:
            loop = self._owned_loop(owner, loop_id)
            if loop is None or loop_rules.draft_pr_refusal(loop, record) is not None:
                return False
            if loop["draft_pr"] != record:
                loop.update(draft_pr=json.loads(dump_store_json(record)), updated_at=datetime.now(timezone.utc))
            return True

    def add_experiment(self, owner, loop_id, number, override, change, first_run, *, control_model=None,
                       base_experiment=None, base_rationale=None, proposed_edit=None, proposed_estimate_usd=None):
        loop = self._running_loop(owner, loop_id)
        if loop is None or loop["waiting_since"] is None or number != loop["experiments"][-1]["number"] + 1:
            return False
        experiment = self._experiment(loop_id, number, override, change, first_run)
        experiment.update(base_experiment=base_experiment, base_rationale=base_rationale, proposed_edit=proposed_edit,
                          proposed_estimate_usd=proposed_estimate_usd)
        loop["experiments"].append(experiment)
        if control_model is not None:
            loop["preflight"]["control_model"] = control_model
        loop.update(waiting_since=None, pending_change=None, updated_at=datetime.now(timezone.utc))
        return True

    def add_run(self, owner, loop_id, experiment, number, plan):
        loop = self._running_loop(owner, loop_id)
        if loop is None or loop["waiting_since"] is not None:
            return False
        latest = loop["experiments"][-1]
        last_run = latest["runs"][-1]
        if latest["number"] != experiment or last_run["number"] + 1 != number or last_run["collected_at"] is None:
            return False
        latest["runs"].append(self._run(number, plan))
        return True

    def record_experiment_id(self, owner, loop_id, experiment, kitaru_id):
        parent = self._find_experiment(self._running_loop(owner, loop_id), experiment)
        if parent is None or parent["experiment_id"] not in (None, kitaru_id):
            return False
        parent["experiment_id"] = kitaru_id
        return True

    def record_start_sent(self, owner, loop_id, experiment, run, sent_at, *, task_attempt=None):
        saved = self._find_run(self._find_experiment(self._running_loop(owner, loop_id), experiment), run)
        if saved is None or saved["run_id"] is not None:
            return False
        saved["start_sent_at"] = sent_at
        if saved["loop_task_start_attempt"] is None:
            saved["loop_task_start_attempt"] = task_attempt
        return True

    def record_run_interruption(self, owner, loop_id, experiment, run, reason):
        saved = self._find_run(self._find_experiment(self._running_loop(owner, loop_id), experiment), run)
        if saved is None or (saved["run_id"] is None and saved["start_sent_at"] is None) or saved["result"] is not None:
            return False
        if saved["interruption_reason"] is None:
            saved["interruption_reason"] = reason
        return True

    def record_run_task_attempt(self, owner, loop_id, experiment, run, attempt):
        saved = self._find_run(self._find_experiment(self._running_loop(owner, loop_id), experiment), run)
        if (saved is None or saved["result"] is not None
                or saved["loop_task_start_attempt"] not in (None, attempt)
                or not any(t["attempt"] == attempt for t in self._tasks.get(loop_id, []))):
            return False
        saved["loop_task_start_attempt"] = attempt
        return True

    def record_run_id(self, owner, loop_id, experiment, run, kitaru_id):
        saved = self._find_run(self._find_experiment(self._running_loop(owner, loop_id), experiment), run)
        if saved is None or saved["run_id"] not in (None, kitaru_id):
            return False
        if any(other is not saved and other["run_id"] == kitaru_id for loop in self._loops.values()
               for parent in loop["experiments"] for other in parent["runs"]):
            return False
        saved["run_id"] = kitaru_id
        return True

    def record_provisional(self, owner, loop_id, experiment, run, sessions):
        saved = self._find_run(self._find_experiment(self._running_loop(owner, loop_id), experiment), run)
        if saved is None or saved["result"] is not None:
            return False
        saved["provisional"] = json.loads(dump_store_json(sessions))
        return True

    def collect_run(self, owner, loop_id, experiment, run, result, collected_at, *, needs_change, unused_evaluators=(),
                    remove_unused=False, experiment_state="running", control_resolution=None):
        loop = self._running_loop(owner, loop_id)
        found = self._find_experiment(loop, experiment)
        saved = self._find_run(found, run)
        if saved is None or saved["run_id"] is None or saved["run_id"] != result["run_id"] or saved["collected_at"] is not None:
            return False
        summary = json.loads(dump_store_json(result))
        evidence = summary.pop("rows")
        if control_resolution:
            loop["preflight"].update(control_resolution)
        saved.update(result=summary, evidence=evidence, provisional=None, collected_at=collected_at)
        for worker in self._workers.get((loop_id, experiment, run), []):
            worker["worker_token"] = None
        loop.update(waiting_since=collected_at if needs_change else None, updated_at=datetime.now(timezone.utc))
        found["state"] = experiment_state
        if unused_evaluators:
            loop["preflight"]["removed_evaluators"] = json.loads(dump_store_json(list(unused_evaluators)))
        if remove_unused and (refs := {item["evaluator"] for item in unused_evaluators}):
            config, checked = loop["config"], loop["preflight"]
            config["evaluators"] = [item for item in config.get("evaluators", []) if item["ref"] not in refs]
            checked.update(
                evaluators=[ref for ref in checked.get("evaluators", []) if ref not in refs],
                evaluator_specs=[spec for spec in checked.get("evaluator_specs", [])
                                 if loop_rules.evaluator_ref(spec) not in refs],
            )
        return True

    def transition(self, owner, loop_id, from_statuses, to_status, outcome, reason=None):
        validate_transition(to_status, outcome)
        loop = self._running_loop(owner, loop_id)
        if loop is None or "running" not in from_statuses:
            return False
        loop.update(status=to_status, outcome=outcome, reason=reason, waiting_since=None,
                    pending_change=None, updated_at=datetime.now(timezone.utc))
        for experiment in loop["experiments"]:
            for run in experiment["runs"]:
                run["provisional"] = None
        for (worker_loop, _experiment, _run), workers in self._workers.items():
            if worker_loop == loop_id:
                for worker in workers:
                    worker["worker_token"] = None
        return True

    def add_run_worker(self, owner, loop_id, experiment, run, worker: RunWorker):
        saved = self._find_run(self._find_experiment(self._running_loop(owner, loop_id), experiment), run)
        if saved is None or saved["run_id"] is None or saved["collected_at"] is not None:
            return False
        workers = self._workers.setdefault((loop_id, experiment, run), [])
        if any(item["job_id"] == worker.job_id for item in workers):
            return False
        workers.append({
            "job_id": worker.job_id, "worker_id": worker.worker_id, "worker_token": worker.token,
            "token_expires_at": worker.token_expires_at, "worker_deleted_at": None,
        })
        if saved["deadline_at"] is None:
            saved["deadline_at"] = worker.token_expires_at
        return True

    def run_workers(self, owner, loop_id, experiment, run):
        if self._owned_loop(owner, loop_id) is None:
            return []
        workers = sorted(self._workers.get((loop_id, experiment, run), []), key=lambda worker: worker["job_id"])
        return [{
            "job_id": worker["job_id"], "worker_id": worker["worker_id"], "has_token": worker["worker_token"] is not None,
            "token_expires_at": worker["token_expires_at"], "worker_deleted_at": worker["worker_deleted_at"],
        } for worker in workers]

    def workers_to_delete(self, owner, loop_id):
        loop = self._owned_loop(owner, loop_id)
        if loop is None:
            return []
        found = []
        for (worker_loop, experiment, run), workers in sorted(self._workers.items()):
            if worker_loop != loop_id:
                continue
            saved = self._find_run(self._find_experiment(loop, experiment), run)
            if loop["status"] == "running" and saved["collected_at"] is None:
                continue
            found += [
                {"experiment_number": experiment, "run_number": run, "job_id": worker["job_id"], "worker_id": worker["worker_id"]}
                for worker in sorted(workers, key=lambda worker: worker["job_id"])
                if worker["worker_id"] is not None and worker["worker_deleted_at"] is None
            ]
        return found

    def record_worker_deleted(self, owner, loop_id, experiment, run, job_id, deleted_at):
        if self._owned_loop(owner, loop_id) is None:
            return False
        for worker in self._workers.get((loop_id, experiment, run), []):
            if worker["job_id"] == job_id and worker["worker_deleted_at"] is None:
                worker.update(worker_deleted_at=deleted_at, worker_token=None)
                return True
        return False

    def leave_provisional(self, loop_id, sessions):
        """Put the value on each Run of the Loop, as a write that does not know the rule of the column."""
        for experiment in self._loops[loop_id]["experiments"]:
            for run in experiment["runs"]:
                run["provisional"] = deepcopy(sessions)

    def seed_assignments(self, loop_id, experiment, run, deadline, workers):
        """Test setup only: a deadline and workers that `add_run_worker` does not permit, for example a worker with no token."""
        saved = self._find_run(self._find_experiment(self._loops[loop_id], experiment), run)
        saved["deadline_at"] = deadline
        self._workers[loop_id, experiment, run] = [
            {"job_id": job_id, "worker_id": worker_id, "worker_token": token, "token_expires_at": None,
             "worker_deleted_at": None}
            for job_id, worker_id, token in workers
        ]

    def add_loop_task(self, owner, loop_id, secret_hash, *, experiment=None, run=None):
        if self._running_loop(owner, loop_id) is None:
            return None
        tasks = self._tasks.setdefault(loop_id, [])
        tasks.append({
            "loop_id": loop_id, "attempt": len(tasks) + 1, "secret_hash": secret_hash, "state": "starting",
            "task_arn": None, "task_definition_arn": None, "created_at": datetime.now(timezone.utc),
            "first_poll_at": None, "last_poll_at": None, "contract_version": None, "stop_reason": None,
            "experiment_number": experiment, "run_number": run,
            "terminal_failure": False, "supervisor_precheck": False, "failure_details": None, "secret_retained": False,
        })
        return len(tasks)

    def end_loop_task(self, loop_id, attempt, state, stop_reason=None, *, terminal_failure=False):
        validate_task_end(state)
        task = next((item for item in self._tasks.get(loop_id, []) if item["attempt"] == attempt), None)
        if task is None or (task["state"] not in LIVE_TASK_STATES and not task["secret_retained"]):
            return False
        task.update(state=state, stop_reason=stop_reason, terminal_failure=terminal_failure, secret_retained=False)
        return True

    def _newest_task(self, loop_id):
        tasks = self._tasks.get(loop_id)
        return (tasks[-1], self._loops[loop_id]["status"]) if tasks else (None, None)

    def observe_loop_task(self, loop_id, attempt, last_poll_at, state, reason, *, terminal_failure=False, details=None):
        validate_task_end(state)
        task, status = self._newest_task(loop_id)
        if (status != "running" or task is None or task["attempt"] != attempt
                or task["state"] not in LIVE_TASK_STATES
                or (not terminal_failure and task["last_poll_at"] != last_poll_at)):
            return False
        task.update(state=state, stop_reason=reason, terminal_failure=terminal_failure,
                    failure_details=deepcopy(details), secret_retained=True)
        return True

    def list_loop_tasks(self, loop_id):
        return deepcopy(self._tasks.get(loop_id, []))

    def latest_loop_task(self, loop_id):
        return deepcopy(self._newest_task(loop_id)[0])

    def record_loop_task_arns(self, loop_id, attempt, *, task_definition_arn=None, task_arn=None, supervisor_precheck=None):
        for task in self._tasks.get(loop_id, []):
            if task["attempt"] == attempt:
                if task_definition_arn is not None:
                    task["task_definition_arn"] = task_definition_arn
                if task_arn is not None:
                    task["task_arn"] = task_arn
                if supervisor_precheck is not None:
                    task["supervisor_precheck"] = supervisor_precheck
                return True
        return False

    def accepts_loop_task(self, loop_id, secret_hash):
        return task_accepts(*self._newest_task(loop_id), secret_hash)

    def record_poll(self, loop_id, secret_hash, contract_version, polled_at, *, last=False, refused_reason=None):
        task, loop_status = self._newest_task(loop_id)
        if not task_accepts(task, loop_status, secret_hash):
            return None
        if task["secret_retained"]:
            return PollResult()
        if refused_reason is not None:
            task.update(state="failed_start", contract_version=contract_version, stop_reason=refused_reason,
                        terminal_failure=True, secret_retained=True)
            return PollResult()
        task.update(state="exited" if last else "alive", contract_version=contract_version, last_poll_at=polled_at,
                    first_poll_at=task["first_poll_at"] or polled_at)
        if last:
            return PollResult()
        experiment = self._loops[loop_id]["experiments"][-1]
        run = experiment["runs"][-1]
        if not run_is_open(run, polled_at):
            return PollResult()
        workers = self._workers.get((loop_id, experiment["number"], run["number"]), [])
        return PollResult(run["deadline_at"], tuple(
            {"run_id": run["run_id"], "job_id": worker["job_id"], "worker_id": worker["worker_id"],
             "worker_token": worker["worker_token"]}
            for worker in sorted(workers, key=lambda worker: worker["job_id"])
            if worker["worker_token"] is not None
        ))
