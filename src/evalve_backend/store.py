"""Synchronous Evalve storage. Async routes call the store through asyncio.to_thread.

An omitted owner scope (None) permits shared reads. Every write to a Loop requires the Loop owner.
A Loop task has no account: its functions take the Loop ID, and a poll proves itself with the hash
of its secret.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal, NamedTuple, Protocol
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from evalve_backend import loop_rules
from evalve_backend.database import connection_options
from evalve_backend.loop_models import ReplayEvidence
from evalve_backend.settings import Settings
from evalve_backend.task_sizing import TaskSize


@dataclass(frozen=True)
class LoopStart:
    owner_account_id: str
    name: str
    slug: str
    agent_id: str
    config: dict
    preflight: dict
    idempotency_key: str
    request_hash: str
    task_size: TaskSize | None = None
    legacy_request_hash: str | None = None


@dataclass(frozen=True)
class RunPlan:
    estimated_cost_usd: Decimal
    cohort_version_id: str
    agent_version_id: str
    submit_started_at: datetime


REPLAY_CHUNK_CHARACTERS = 4_000
# Bump when verdict or serialization logic changes Replay text without changing its schema.
REPLAY_CHUNK_FORMAT_VERSION = 2


def _replay_chunk_layout(model: type[ReplayEvidence], chunk_size: int) -> str:
    # Preserve the order of schema properties because model_dump emits Replay fields in declaration order.
    layout = [model.model_json_schema(mode="serialization"), chunk_size]
    return hashlib.sha256(json.dumps(layout, separators=(",", ":")).encode()).hexdigest()


REPLAY_CHUNK_LAYOUT = _replay_chunk_layout(ReplayEvidence, REPLAY_CHUNK_CHARACTERS)


class ReplayKey(NamedTuple):
    loop_id: str
    experiment: int
    run: int
    replay_id: str


@dataclass(frozen=True)
class StartResult:
    disposition: Literal["created", "replayed", "key_conflict", "slug_conflict"]
    loop_id: str | None = None


@dataclass(frozen=True)
class PollResult:
    """What an accepted poll of a Loop task reads: the deadline and the Assignments of the open Run.

    Each Assignment has `run_id` (the Kitaru ID of the Run), `job_id`, `worker_id` and `worker_token`.
    The tokens never go into a repr.
    """

    run_deadline: datetime | None = None
    assignments: tuple[dict, ...] = field(default=(), repr=False)


@dataclass(frozen=True)
class RunWorker:
    """The Kitaru worker that the backend registered for one job of a Run. The token never goes into a repr."""

    job_id: str
    worker_id: str
    token: str = field(repr=False)
    token_expires_at: datetime


# Normal live and ended states. Observed failures retain authentication only until cleanup.
LIVE_TASK_STATES = ("starting", "alive")
ENDED_TASK_STATES = ("exited", "stopped", "failed_start")


def validate_task_end(state: str) -> None:
    """Refuse a state that does not end the secret of a Loop task."""
    if state not in ENDED_TASK_STATES:
        raise ValueError(f"Invalid end state of a Loop task: {state!r}.")


def task_accepts(task: dict | None, loop_status: str | None, secret_hash: str) -> bool:
    """The rule for the secret of a Loop task. `task` is the newest row of the Loop."""
    return (task is not None and loop_status == "running"
            and (task["state"] in LIVE_TASK_STATES or task.get("secret_retained", False))
            and hmac.compare_digest(task["secret_hash"], secret_hash))


def run_is_open(run: dict | None, now: datetime) -> bool:
    """Whether the newest Run of a Loop has Assignments to give: a Kitaru ID, no result, and a deadline to come."""
    return (run is not None and run["run_id"] is not None and run["collected_at"] is None
            and run["deadline_at"] is not None and run["deadline_at"] > now)


def open_run_provisional(run: dict, loop_status: str) -> list | None:
    """The Provisional results that a read gives for a Run: the stored value of the open Run, else none.

    `collect_run` and `transition` clear the column. A backend from before migration 16 does neither, so
    after a return to such a backend the column can hold a value for a Run that is not open.
    """
    return run["provisional"] if run["result"] is None and loop_status == "running" else None


class LoopLock(Protocol):
    def release(self) -> None: ...


CatalogWrite = Literal["saved", "replayed", "conflict", "superseded", "missing"]
CATALOG_ATTEMPT_RETENTION = timedelta(days=7)
CATALOG_ATTEMPT_PRUNE_BATCH = 100


JudgeUsageWrite = Literal["saved", "replayed", "conflict"]


class Store(Protocol):
    def record_judge_usage(self, task_id: UUID, attempt: int, calls: list[dict]) -> JudgeUsageWrite: ...

    def judge_usage_for_tasks(self, task_ids: set[UUID]) -> dict[tuple[str, int], list[dict]]: ...

    def begin_model_catalog_attempt(
        self, version_id: UUID, request_id: UUID, owner: str, run_spec_fingerprint: str,
        binding_revisions: dict[str, str | None] | None, started_at: datetime,
    ) -> dict: ...

    def get_model_catalog_attempt(self, version_id: UUID, request_id: UUID) -> dict | None: ...
    def get_model_catalog(self, version_id: UUID) -> dict | None: ...

    def publish_model_catalog(
        self, version_id: UUID, request_id: UUID, attempt_number: int, result: dict, result_hash: str, now: datetime,
    ) -> CatalogWrite: ...

    def lock_loop(self, loop_id: str) -> LoopLock | None:
        """Take the Loop's step lock without waiting. None when another call holds it."""
        ...

    def find_start(self, owner: str, key: str, request_hash: str, legacy_request_hash: str | None = None) -> StartResult | None: ...
    def start_loop(self, start: LoopStart, first_run: RunPlan) -> StartResult: ...
    def get_loop(self, owner: str | None, loop_id: str) -> dict | None: ...
    def list_loops(self, owner: str | None, *, status: str | None = None, agent_id: str | None = None,
                   limit: int = 50, before: tuple[datetime, str] | None = None) -> list[dict]: ...
    def get_run(self, owner: str | None, loop_id: str, experiment: int, run: int) -> dict | None: ...
    def get_replay_chunk(self, key: ReplayKey, offset: int) -> dict | None: ...
    def save_replay_chunks(self, key: ReplayKey, control_run: int, revision: str, text: str) -> None: ...
    def expire_waiting_loop(self, owner: str, loop_id: str, waiting_since: datetime, reason: str) -> bool: ...
    def record_draft_pr(self, owner: str, loop_id: str, record: dict) -> bool:
        """Store the report on the Draft PR of a Loop. False when the store refuses it.

        The Loop must be `completed` with the outcome `passed`, and its config must have `draft_pr` true.
        A record with the state `opened` or `not_created` is final: only the same record is accepted
        again. A record with the state `failed` can be replaced.
        """
        ...

    def add_experiment(self, owner: str, loop_id: str, number: int, override: dict, change: str,
                       first_run: RunPlan, *, control_model: str | None = None,
                       base_experiment: int | None = None, base_rationale: str | None = None,
                       proposed_edit: dict | None = None,
                       proposed_estimate_usd: Decimal | None = None) -> bool: ...
    def add_run(self, owner: str, loop_id: str, experiment: int, number: int, plan: RunPlan) -> bool: ...
    def record_experiment_id(self, owner: str, loop_id: str, experiment: int, kitaru_id: str) -> bool: ...
    def record_start_sent(self, owner: str, loop_id: str, experiment: int, run: int, sent_at: datetime, *,
                          task_attempt: int | None = None) -> bool: ...
    def record_run_id(self, owner: str, loop_id: str, experiment: int, run: int, kitaru_id: str) -> bool: ...
    def record_run_interruption(self, owner: str, loop_id: str, experiment: int, run: int, reason: str) -> bool:
        """Checkpoint cancellation's cause before calling Kitaru, so a retry preserves it."""
        ...

    def record_run_task_attempt(self, owner: str, loop_id: str, experiment: int, run: int, attempt: int) -> bool:
        """Pin the initial Loop-task attempt of a Run once, before its first submit."""
        ...

    def record_provisional(self, owner: str, loop_id: str, experiment: int, run: int, sessions: list[dict]) -> bool:
        """Store the Provisional results of the open Run (`loop_rules.provisional_sessions`).

        False, with no change, when the Run has a result or when its Loop is not running: a collected Run
        and a Run of an ended Loop have no Provisional results (ADR 0014 points 13 and 14). The write does
        not change `updated_at` of the Loop, because a Provisional result decides nothing.
        """
        ...

    def collect_run(self, owner: str, loop_id: str, experiment: int, run: int, result: dict,
                    collected_at: datetime, *, needs_change: bool, unused_evaluators: list[dict] = (),
                    remove_unused: bool = False, experiment_state: str = "running",
                    control_resolution: dict | None = None) -> bool:
        """Store the result of a Run and erase the worker tokens of the Run, in one transaction.

        `unused_evaluators` (`{"evaluator": "name@version", "reason": ...}`) are the evaluators that apply
        to no session (`loop_rules.unused_evaluators`). The preflight records them as `removed_evaluators`
        in the same transaction, also when the Loop ends after this Run. An empty list records nothing, so
        a later Run does not erase the record. With `remove_unused`, they also go from the settings of the
        Loop: the collect that ends the Control Experiment of a Loop that goes on gives it, so no later
        Experiment runs them.
        `needs_change` is true when the Loop waits after the Run for a change:
        the collect time becomes `waiting_since`, from which the wait limit counts.
        `experiment_state` is the state of the Experiment with this Run (`loop_rules.experiment_state`).
        It is stored in the same transaction, so the state and the Runs agree: the n-th complete Run makes
        the Experiment `complete` or `confirming`, the 2n-th makes it `passed` or `not_passed`, and two
        incomplete Runs in a row make it `incomplete`.
        That same collect can record the resolved baseline or its error with the Run result.
        """
        ...

    def transition(self, owner: str, loop_id: str, from_statuses: tuple[str, ...], to_status: str,
                   outcome: str, reason: str | None = None) -> bool:
        """End a running Loop and erase each worker token of the Loop, in one transaction."""
        ...

    def add_run_worker(self, owner: str, loop_id: str, experiment: int, run: int, worker: RunWorker) -> bool:
        """Store the worker of one job of an open Run of a running Loop. False when the job has a worker.

        The expiry of the first worker of the Run becomes the deadline of the Run, one time.
        """
        ...

    def run_workers(self, owner: str, loop_id: str, experiment: int, run: int) -> list[dict]:
        """The workers of a Run, in the order of the job IDs: `job_id`, `worker_id`, `token_expires_at`,
        `worker_deleted_at`, and `has_token` in place of the token."""
        ...

    def workers_to_delete(self, owner: str, loop_id: str) -> list[dict]:
        """The workers of a Loop that are still in Kitaru and that no Run needs: those of each
        collected Run, and each worker when the Loop is not running. No row has a token."""
        ...

    def record_worker_deleted(self, owner: str, loop_id: str, experiment: int, run: int, job_id: str,
                              deleted_at: datetime) -> bool:
        """Record that the worker of a job is gone from Kitaru, and erase its token."""
        ...

    def add_loop_task(self, owner: str, loop_id: str, secret_hash: str, *,
                      experiment: int | None = None, run: int | None = None) -> int | None:
        """Add the next Loop task of a running Loop, with the Run that is open. Returns its attempt.

        The new row is the newest row, so the secret of each earlier Loop task stops being valid.
        """
        ...

    def end_loop_task(self, loop_id: str, attempt: int, state: str, stop_reason: str | None = None, *,
                      terminal_failure: bool = False) -> bool:
        """Revoke a live or retained secret after replacement or settled cancellation."""
        ...

    def observe_loop_task(self, loop_id: str, attempt: int, last_poll_at: datetime | None, state: str,
                          reason: str, *, terminal_failure: bool = False, details: dict | None = None) -> bool:
        """Record a failure unless a newer poll invalidates it; retain authentication until cleanup."""
        ...

    def latest_loop_task(self, loop_id: str) -> dict | None: ...

    def list_loop_tasks(self, loop_id: str) -> list[dict]: ...

    def record_loop_task_arns(self, loop_id: str, attempt: int, *, task_definition_arn: str | None = None,
                              task_arn: str | None = None, supervisor_precheck: bool | None = None) -> bool: ...

    def accepts_loop_task(self, loop_id: str, secret_hash: str) -> bool:
        """Whether a poll with this secret is accepted now. Changes nothing."""
        ...

    def record_poll(self, loop_id: str, secret_hash: str, contract_version: int, polled_at: datetime, *,
                    last: bool = False, refused_reason: str | None = None) -> PollResult | None:
        """Record one poll of a Loop task and read its Assignments. None when the secret is refused.

        `refused_reason` says that the contract version is refused: the Loop task becomes a failed
        start with that reason, and the poll gets no Assignment. `last` ends a live task's secret.
        A task awaiting cleanup keeps authentication but receives no Assignments or heartbeat updates.
        """
        ...


# Keep the v1 SQL migration frozen when the Loop rules change. Tests exercise the
# allowed pairs against PostgreSQL and the in-memory implementation.
_TERMINAL_PAIRS = frozenset(loop_rules.END_STATES.values()) | {
    ("completed", "passed"), ("completed", "already_passing"),
}


def validate_transition(status: str, outcome: str) -> None:
    if (status, outcome) not in _TERMINAL_PAIRS:
        raise ValueError(f"Invalid terminal Loop state: {status!r}, {outcome!r}.")


def judge_calls_for_pricing(calls: list[dict], reported_at: datetime | None) -> list[dict]:
    """Use the first receipt of this attempt for calls that omitted their start time.

    Rows stored before receipts were recorded retain the Kitaru timestamp fallback during collection.
    """
    if reported_at is None:
        return calls
    receipt = {"started_at": reported_at.isoformat()}
    return [receipt | call for call in calls]


def dump_store_json(value) -> str:
    """Encode persisted JSON, keeping amounts exact when callers pass a Decimal."""
    def encode(item):
        if isinstance(item, Decimal):
            return str(item)
        raise TypeError(f"{type(item).__name__} is not JSON serializable")

    return json.dumps(value, default=encode, allow_nan=False)


def _jsonb(value) -> Jsonb:
    return Jsonb(value, dumps=dump_store_json)


def _find_start(connection, owner, key, request_hash, legacy_request_hash=None) -> StartResult | None:
    current = connection.execute(
        "SELECT id, request_hash FROM loops WHERE owner_account_id = %s AND idempotency_key = %s",
        (owner, key),
    ).fetchone()
    if current is None:
        return None
    if current["request_hash"] not in (request_hash, legacy_request_hash):
        return StartResult("key_conflict")
    return StartResult("replayed", current["id"])


def _lock_running_loop(connection, owner, loop_id) -> dict | None:
    # Every mutation locks the Loop before touching child rows. The caller can
    # commit a checkpoint independently of the Loop-steps advisory lock.
    return connection.execute("""
        SELECT waiting_since FROM loops
        WHERE id = %s AND owner_account_id = %s AND status = 'running'
        FOR UPDATE
    """, (loop_id, owner)).fetchone()


def _insert_experiment(connection, loop_id, number, override, change, *, base_experiment=None,
                       base_rationale=None, proposed_edit=None, proposed_estimate_usd=None) -> None:
    connection.execute("""
        INSERT INTO experiments (loop_id, number, name, override, change, base_experiment, base_rationale,
                                 proposed_edit, proposed_estimate_usd)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
    """, (loop_id, number, f"evalve-{loop_id}-exp-{number}", _jsonb(override), change, base_experiment,
          base_rationale, _jsonb(proposed_edit) if proposed_edit is not None else None, proposed_estimate_usd))


def _insert_run(connection, loop_id, experiment, number, plan: RunPlan) -> None:
    connection.execute("""
        INSERT INTO runs (loop_id, experiment_number, number, estimated_cost_usd,
                          cohort_version_id, agent_version_id, submit_started_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
    """, (loop_id, experiment, number, plan.estimated_cost_usd, plan.cohort_version_id,
          plan.agent_version_id, plan.submit_started_at))


def _newest_task(connection, loop_id, *, lock: bool) -> tuple[dict | None, str | None]:
    """The newest Loop task of a Loop and the status of the Loop.

    A poll that writes locks the Loop first. A new Loop task and the end of the Loop wait for the
    poll, and the poll waits for them, so it never accepts the secret of an older row.
    """
    loop = connection.execute(
        "SELECT status FROM loops WHERE id = %s" + (" FOR SHARE" if lock else ""), (loop_id,),
    ).fetchone()
    if loop is None:
        return None, None
    task = connection.execute("""
        SELECT * FROM loop_tasks WHERE loop_id = %s ORDER BY attempt DESC LIMIT 1
    """ + ("FOR UPDATE" if lock else ""), (loop_id,)).fetchone()
    return task, loop["status"]


def _remove_evaluators(connection, loop_id: str, refs: list[str]) -> None:
    """Remove evaluators from the config and from the preflight. `collect_run` records them.

    The steps read the evaluators of a later Experiment from the preflight, and the status shows the
    config as the setup, so the two must agree. Each list keeps its order.
    """
    connection.execute("""
        UPDATE loops SET
            config = jsonb_set(config, '{evaluators}', COALESCE((
                SELECT jsonb_agg(item ORDER BY position)
                FROM jsonb_array_elements(config -> 'evaluators') WITH ORDINALITY AS listed(item, position)
                WHERE NOT (item ->> 'ref') = ANY(%(refs)s)
            ), '[]'::jsonb)),
            preflight = preflight || jsonb_build_object(
                'evaluators', COALESCE((
                    SELECT jsonb_agg(item ORDER BY position)
                    FROM jsonb_array_elements_text(preflight -> 'evaluators') WITH ORDINALITY AS listed(item, position)
                    WHERE NOT item = ANY(%(refs)s)
                ), '[]'::jsonb),
                'evaluator_specs', COALESCE((
                    SELECT jsonb_agg(item ORDER BY position)
                    FROM jsonb_array_elements(preflight -> 'evaluator_specs') WITH ORDINALITY AS listed(item, position)
                    WHERE NOT ((item ->> 'evaluator') || '@' || (item ->> 'version')) = ANY(%(refs)s)
                ), '[]'::jsonb)
            ),
            updated_at = now()
        WHERE id = %(loop_id)s
    """, {"refs": refs, "loop_id": loop_id})


def loop_lock_key(loop_id: str) -> int:
    """The one-bigint advisory lock of a Loop. Migrations use the separate two-integer namespace."""
    return int.from_bytes(hashlib.sha256(loop_id.encode()).digest()[:8], "big", signed=True)


class _AdvisoryLock:
    """A session advisory lock, held by its own connection until release."""

    def __init__(self, connection: psycopg.Connection, key: int):
        self._connection = connection
        self._key = key

    def release(self) -> None:
        try:
            self._connection.execute("SELECT pg_advisory_unlock(%s::bigint)", (self._key,))
        finally:
            # Closing the session also frees the lock if the unlock failed.
            self._connection.close()


class PostgresStore:
    def __init__(self, settings: Settings):
        self._options = connection_options(settings, settings.db_name)

    def _connect(self):
        return psycopg.connect(**self._options, row_factory=dict_row)

    def record_judge_usage(self, task_id: UUID, attempt: int, calls: list[dict]) -> JudgeUsageWrite:
        with self._connect() as connection:
            inserted = connection.execute("""
                INSERT INTO judge_usage (task_id, attempt, calls) VALUES (%s, %s, %s)
                ON CONFLICT (task_id, attempt) DO NOTHING
                RETURNING 1
            """, (task_id, attempt, Jsonb(calls))).fetchone()
            if inserted:
                return "saved"
            existing = connection.execute("""
                SELECT calls FROM judge_usage WHERE task_id = %s AND attempt = %s
            """, (task_id, attempt)).fetchone()
            return "replayed" if existing["calls"] == calls else "conflict"

    def judge_usage_for_tasks(self, task_ids: set[UUID]) -> dict[tuple[str, int], list[dict]]:
        if not task_ids:
            return {}
        with self._connect() as connection:
            rows = connection.execute("""
                SELECT task_id, attempt, calls, reported_at FROM judge_usage WHERE task_id = ANY(%s)
            """, (list(task_ids),)).fetchall()
        return {(str(row["task_id"]), row["attempt"]): judge_calls_for_pricing(row["calls"], row["reported_at"])
                for row in rows}

    def begin_model_catalog_attempt(
        self, version_id: UUID, request_id: UUID, owner: str, run_spec_fingerprint: str,
        binding_revisions: dict[str, str | None] | None, started_at: datetime,
    ) -> dict:
        with self._connect() as connection:
            expired = connection.execute("""
                SELECT a.number FROM model_catalog_attempts a
                WHERE a.started_at <= %s AND NOT EXISTS (
                    SELECT 1 FROM model_catalogs c
                    WHERE c.agent_version_id = a.agent_version_id AND c.attempt_number = a.number
                )
                ORDER BY a.started_at, a.number
                LIMIT %s FOR UPDATE OF a SKIP LOCKED
            """, (started_at - CATALOG_ATTEMPT_RETENTION, CATALOG_ATTEMPT_PRUNE_BATCH)).fetchall()
            if expired:
                # Recheck the current catalog after locking candidates. A publication could
                # have made an attempt current after the earlier statement's snapshot.
                connection.execute("""
                    DELETE FROM model_catalog_attempts a WHERE a.number = ANY(%s) AND NOT EXISTS (
                        SELECT 1 FROM model_catalogs c
                        WHERE c.agent_version_id = a.agent_version_id AND c.attempt_number = a.number
                    )
                """, ([attempt["number"] for attempt in expired],))
            connection.execute("""
                INSERT INTO model_catalog_attempts (
                    agent_version_id, request_id, owner_account_id, run_spec_fingerprint,
                    binding_revisions, started_at
                ) VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (agent_version_id, request_id) DO NOTHING
            """, (version_id, request_id, owner, run_spec_fingerprint,
                  _jsonb(binding_revisions) if binding_revisions is not None else None, started_at))
            return connection.execute("""
                SELECT * FROM model_catalog_attempts WHERE agent_version_id = %s AND request_id = %s
            """, (version_id, request_id)).fetchone()

    def get_model_catalog_attempt(self, version_id: UUID, request_id: UUID) -> dict | None:
        with self._connect() as connection:
            return connection.execute("""
                SELECT * FROM model_catalog_attempts WHERE agent_version_id = %s AND request_id = %s
            """, (version_id, request_id)).fetchone()

    def get_model_catalog(self, version_id: UUID) -> dict | None:
        with self._connect() as connection:
            return connection.execute("""
                SELECT a.run_spec_fingerprint, a.binding_revisions, a.started_at, c.result
                FROM model_catalogs c JOIN model_catalog_attempts a
                    ON a.agent_version_id = c.agent_version_id AND a.number = c.attempt_number
                WHERE c.agent_version_id = %s
            """, (version_id,)).fetchone()

    def publish_model_catalog(
        self, version_id: UUID, request_id: UUID, attempt_number: int, result: dict, result_hash: str, now: datetime,
    ) -> CatalogWrite:
        with self._connect() as connection:
            attempt = connection.execute("""
                SELECT number, result_hash, started_at FROM model_catalog_attempts
                WHERE agent_version_id = %s AND request_id = %s AND number = %s FOR UPDATE
            """, (version_id, request_id, attempt_number)).fetchone()
            if attempt is None:
                return "missing"
            if attempt["result_hash"] is not None:
                return "replayed" if attempt["result_hash"] == result_hash else "conflict"
            if attempt["started_at"] <= now - CATALOG_ATTEMPT_RETENTION:
                return "missing"
            # The upsert locks the current catalog and compares attempt numbers in the same transaction.
            saved = connection.execute("""
                INSERT INTO model_catalogs (agent_version_id, attempt_number, result)
                VALUES (%s, %s, %s)
                ON CONFLICT (agent_version_id) DO UPDATE
                    SET attempt_number = excluded.attempt_number, result = excluded.result
                    WHERE model_catalogs.attempt_number < excluded.attempt_number
            """, (version_id, attempt["number"], _jsonb(result)))
            if not saved.rowcount:
                return "superseded"
            connection.execute("""
                UPDATE model_catalog_attempts SET result_hash = %s WHERE number = %s
            """, (result_hash, attempt["number"]))
            return "saved"

    def lock_loop(self, loop_id: str) -> LoopLock | None:
        key = loop_lock_key(loop_id)
        connection = psycopg.connect(**self._options, autocommit=True)
        try:
            (taken,) = connection.execute("SELECT pg_try_advisory_lock(%s::bigint)", (key,)).fetchone()
        except BaseException:
            connection.close()
            raise
        if not taken:
            connection.close()
            return None
        return _AdvisoryLock(connection, key)

    def find_start(self, owner: str, key: str, request_hash: str, legacy_request_hash: str | None = None) -> StartResult | None:
        with self._connect() as connection:
            return _find_start(connection, owner, key, request_hash, legacy_request_hash)

    def start_loop(self, start: LoopStart, first_run: RunPlan) -> StartResult:
        with self._connect() as connection:
            existing = _find_start(
                connection, start.owner_account_id, start.idempotency_key, start.request_hash, start.legacy_request_hash
            )
            if existing is not None:
                return existing

            loop_id = str(uuid4())
            inserted = connection.execute("""
                INSERT INTO loops (id, owner_account_id, name, slug, agent_id,
                                   config, preflight, idempotency_key, request_hash, task_size)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT DO NOTHING
                RETURNING id
            """, (loop_id, start.owner_account_id, start.name, start.slug, start.agent_id,
                  _jsonb(start.config), _jsonb(start.preflight), start.idempotency_key, start.request_hash,
                  _jsonb(asdict(start.task_size)) if start.task_size is not None else None))
            if inserted.fetchone() is None:
                # A concurrent start may have committed while the INSERT waited.
                return _find_start(
                    connection, start.owner_account_id, start.idempotency_key, start.request_hash, start.legacy_request_hash
                ) or StartResult("slug_conflict")

            connection.execute("""
                INSERT INTO experiments (loop_id, number, name, override, change)
                VALUES (%s, 0, %s, '{}'::jsonb, 'Unchanged control')
            """, (loop_id, f"evalve-{loop_id}-exp-0"))
            _insert_run(connection, loop_id, 0, 1, first_run)
            return StartResult("created", loop_id)

    def get_loop(self, owner: str | None, loop_id: str) -> dict | None:
        """Return ordered Experiment and Run summaries from a consistent snapshot."""
        with self._connect() as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            loop = connection.execute("""
                SELECT id AS loop_id, owner_account_id, name, slug, agent_id, status, outcome, reason,
                       config, preflight, pending_change, waiting_since, draft_pr, task_size, created_at, updated_at
                FROM loops WHERE (%s::text IS NULL OR owner_account_id = %s) AND id = %s
            """, (owner, owner, loop_id)).fetchone()
            if loop is None:
                return None
            self._add_experiments(connection, [loop])
            return loop

    @staticmethod
    def _add_experiments(connection, loops: list[dict]) -> None:
        """Give each Loop its ordered Experiment and Run summaries, with two queries for all of them."""
        by_loop = {loop["loop_id"]: loop for loop in loops}
        for loop in loops:
            loop["experiments"] = []
        if not loops:
            return
        ids = list(by_loop)
        experiments = {}
        for experiment in connection.execute("""
            SELECT loop_id, number, name, override, change, experiment_id, state,
                   base_experiment, base_rationale, proposed_edit, proposed_estimate_usd
            FROM experiments WHERE loop_id = ANY(%s) ORDER BY loop_id, number
        """, (ids,)):
            loop_id = experiment.pop("loop_id")
            experiment["runs"] = []
            experiments[loop_id, experiment["number"]] = experiment
            by_loop[loop_id]["experiments"].append(experiment)
        for run in connection.execute("""
            SELECT loop_id, experiment_number, number, estimated_cost_usd, cohort_version_id,
                   agent_version_id, submit_started_at, start_sent_at, run_id, result, provisional, collected_at,
                   deadline_at, loop_task_start_attempt, interruption_reason
            FROM runs WHERE loop_id = ANY(%s) ORDER BY loop_id, experiment_number, number
        """, (ids,)):
            loop_id = run.pop("loop_id")
            run["provisional"] = open_run_provisional(run, by_loop[loop_id]["status"])
            experiments[loop_id, run.pop("experiment_number")]["runs"].append(run)

    def list_loops(self, owner: str | None, *, status: str | None = None, agent_id: str | None = None,
                   limit: int = 50, before: tuple[datetime, str] | None = None) -> list[dict]:
        """Return one page of Loops, newest first, each in the same form as `get_loop`.

        The list shows the spend and the next action of each Loop, and both come from the Runs.
        One snapshot and three queries serve the page, however many Loops it has.
        """
        before_time, before_id = before if before is not None else (None, None)
        with self._connect() as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            loops = list(connection.execute("""
                SELECT id AS loop_id, owner_account_id, name, slug, agent_id, status, outcome, reason,
                       config, preflight, pending_change, waiting_since, draft_pr, task_size, created_at, updated_at
                FROM loops
                WHERE (%(owner)s::text IS NULL OR owner_account_id = %(owner)s)
                  AND (%(status)s::text IS NULL OR status = %(status)s)
                  AND (%(agent_id)s::text IS NULL OR agent_id = %(agent_id)s)
                  AND (%(before_time)s::timestamptz IS NULL OR (created_at, id) < (%(before_time)s, %(before_id)s))
                ORDER BY created_at DESC, id DESC
                LIMIT %(limit)s
            """, {"owner": owner, "status": status, "agent_id": agent_id, "limit": limit,
                  "before_time": before_time, "before_id": before_id}))
            self._add_experiments(connection, loops)
            return loops

    def get_run(self, owner: str | None, loop_id: str, experiment: int, run: int) -> dict | None:
        """Load a Run with its evidence, including before it has a Kitaru ID."""
        with self._connect() as connection:
            saved = connection.execute("""
                SELECT runs.*, loops.status AS loop_status FROM runs JOIN loops ON loops.id = runs.loop_id
                WHERE (%s::text IS NULL OR loops.owner_account_id = %s) AND runs.loop_id = %s
                  AND experiment_number = %s AND number = %s
            """, (owner, owner, loop_id, experiment, run)).fetchone()
        if saved is not None:
            saved["provisional"] = open_run_provisional(saved, saved.pop("loop_status"))
        return saved

    def get_replay_chunk(self, key: ReplayKey, offset: int) -> dict | None:
        # Later Control Runs can change which evaluations count in previously collected evidence.
        part, within = divmod(offset, REPLAY_CHUNK_CHARACTERS)
        with self._connect() as connection:
            rows = connection.execute("""
                SELECT part, revision, total_characters, content FROM replay_chunks
                WHERE loop_id = %s AND experiment_number = %s AND run_number = %s AND replay_id = %s
                  AND format_version = %s AND layout_hash = %s AND part IN (0, %s, %s)
                  AND control_run = (SELECT coalesce(max(number), 0) FROM runs
                                     WHERE loop_id = %s AND experiment_number = 0 AND collected_at IS NOT NULL)
            """, (*key, REPLAY_CHUNK_FORMAT_VERSION, REPLAY_CHUNK_LAYOUT, part, part + 1, key.loop_id)).fetchall()
        # Part zero supplies the length and revision even for an offset past the end.
        # Unaligned character offsets can span two adjacent parts.
        parts = {row["part"]: row for row in rows}
        if 0 not in parts:
            return None
        content = "".join(parts[n]["content"] for n in (part, part + 1) if n in parts)
        return {"revision": parts[0]["revision"], "total_characters": parts[0]["total_characters"],
                "text": content[within:within + REPLAY_CHUNK_CHARACTERS]}

    def save_replay_chunks(self, key: ReplayKey, control_run: int, revision: str, text: str) -> None:
        # Publishing all parts atomically keeps a concurrent reader on one format and Control decision.
        with self._connect() as connection, connection.cursor() as cursor:
            cursor.executemany("""
                INSERT INTO replay_chunks
                    (loop_id, experiment_number, run_number, replay_id, part, format_version, layout_hash, control_run,
                     revision, total_characters, content)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (loop_id, experiment_number, run_number, replay_id, part) DO UPDATE
                    SET format_version = excluded.format_version, layout_hash = excluded.layout_hash,
                        control_run = excluded.control_run, revision = excluded.revision,
                        total_characters = excluded.total_characters, content = excluded.content
                    WHERE (replay_chunks.format_version, replay_chunks.control_run)
                        < (excluded.format_version, excluded.control_run)
                       OR (replay_chunks.format_version = excluded.format_version
                           AND replay_chunks.control_run = excluded.control_run
                           AND replay_chunks.layout_hash IS DISTINCT FROM excluded.layout_hash)
            """, ((*key, part, REPLAY_CHUNK_FORMAT_VERSION, REPLAY_CHUNK_LAYOUT, control_run, revision, len(text),
                   text[start:start + REPLAY_CHUNK_CHARACTERS])
                  for part, start in enumerate(range(0, len(text), REPLAY_CHUNK_CHARACTERS))))

    def expire_waiting_loop(self, owner: str, loop_id: str, waiting_since: datetime, reason: str) -> bool:
        """Only expire the wait we observed. A concurrent proposal may have cleared it."""
        status, outcome = loop_rules.END_STATES["stop_idle"]
        with self._connect() as connection:
            return connection.execute("""
                UPDATE loops SET status = %s, outcome = %s, reason = %s,
                                 waiting_since = NULL, pending_change = NULL, updated_at = now()
                WHERE id = %s AND owner_account_id = %s AND status = 'running' AND waiting_since = %s
            """, (status, outcome, reason, loop_id, owner, waiting_since)).rowcount == 1

    def record_draft_pr(self, owner: str, loop_id: str, record: dict) -> bool:
        """The rule is in the WHERE clause of one UPDATE, so two reports at the same time cannot replace a
        final record."""
        with self._connect() as connection:
            return connection.execute("""
                UPDATE loops SET draft_pr = %(record)s,
                    updated_at = CASE WHEN draft_pr IS DISTINCT FROM %(record)s THEN now() ELSE updated_at END
                WHERE id = %(loop_id)s AND owner_account_id = %(owner)s
                  AND status = 'completed' AND outcome = 'passed' AND config->'draft_pr' = 'true'::jsonb
                  AND (draft_pr IS NULL OR draft_pr->>'state' = 'failed' OR draft_pr = %(record)s)
            """, {"record": _jsonb(record), "loop_id": loop_id, "owner": owner}).rowcount == 1

    def add_experiment(self, owner: str, loop_id: str, number: int, override: dict, change: str,
                       first_run: RunPlan, *, control_model: str | None = None,
                       base_experiment: int | None = None, base_rationale: str | None = None,
                       proposed_edit: dict | None = None,
                       proposed_estimate_usd: Decimal | None = None) -> bool:
        with self._connect() as connection:
            loop = _lock_running_loop(connection, owner, loop_id)
            if loop is None or loop["waiting_since"] is None:
                return False
            latest = connection.execute(
                "SELECT max(number) AS number FROM experiments WHERE loop_id = %s", (loop_id,),
            ).fetchone()
            if number != latest["number"] + 1:
                return False
            _insert_experiment(connection, loop_id, number, override, change, base_experiment=base_experiment,
                               base_rationale=base_rationale, proposed_edit=proposed_edit,
                               proposed_estimate_usd=proposed_estimate_usd)
            _insert_run(connection, loop_id, number, 1, first_run)
            connection.execute("""
                UPDATE loops SET waiting_since = NULL, pending_change = NULL, updated_at = now(),
                    preflight = CASE WHEN %s::text IS NULL THEN preflight
                        ELSE jsonb_set(preflight, '{control_model}', to_jsonb(%s::text)) END
                WHERE id = %s
            """, (control_model, control_model, loop_id))
            return True

    def add_run(self, owner: str, loop_id: str, experiment: int, number: int, plan: RunPlan) -> bool:
        with self._connect() as connection:
            loop = _lock_running_loop(connection, owner, loop_id)
            if loop is None or loop["waiting_since"] is not None:
                return False
            latest = connection.execute("""
                SELECT experiment_number, number, collected_at FROM runs WHERE loop_id = %s
                ORDER BY experiment_number DESC, number DESC LIMIT 1
            """, (loop_id,)).fetchone()
            if (latest is None or latest["experiment_number"] != experiment or
                    latest["number"] + 1 != number or latest["collected_at"] is None):
                return False
            _insert_run(connection, loop_id, experiment, number, plan)
            return True

    def record_experiment_id(self, owner: str, loop_id: str, experiment: int, kitaru_id: str) -> bool:
        with self._connect() as connection:
            if _lock_running_loop(connection, owner, loop_id) is None:
                return False
            return connection.execute("""
                UPDATE experiments SET experiment_id = %s
                WHERE loop_id = %s AND number = %s AND (experiment_id IS NULL OR experiment_id = %s)
            """, (kitaru_id, loop_id, experiment, kitaru_id)).rowcount == 1

    def record_start_sent(self, owner: str, loop_id: str, experiment: int, run: int, sent_at: datetime, *,
                          task_attempt: int | None = None) -> bool:
        with self._connect() as connection:
            if _lock_running_loop(connection, owner, loop_id) is None:
                return False
            return connection.execute("""
                UPDATE runs SET start_sent_at = %s, loop_task_start_attempt = coalesce(loop_task_start_attempt, %s)
                WHERE loop_id = %s AND experiment_number = %s AND number = %s AND run_id IS NULL
            """, (sent_at, task_attempt, loop_id, experiment, run)).rowcount == 1

    def record_run_interruption(self, owner: str, loop_id: str, experiment: int, run: int, reason: str) -> bool:
        with self._connect() as connection:
            if _lock_running_loop(connection, owner, loop_id) is None:
                return False
            return connection.execute("""
                UPDATE runs SET interruption_reason = coalesce(interruption_reason, %s)
                WHERE loop_id = %s AND experiment_number = %s AND number = %s
                  AND (run_id IS NOT NULL OR start_sent_at IS NOT NULL) AND result IS NULL
            """, (reason, loop_id, experiment, run)).rowcount == 1

    def record_run_task_attempt(self, owner: str, loop_id: str, experiment: int, run: int, attempt: int) -> bool:
        with self._connect() as connection:
            if _lock_running_loop(connection, owner, loop_id) is None:
                return False
            return connection.execute("""
                UPDATE runs SET loop_task_start_attempt = %s
                WHERE loop_id = %s AND experiment_number = %s AND number = %s AND result IS NULL
                  AND (loop_task_start_attempt IS NULL OR loop_task_start_attempt = %s)
                  AND EXISTS (SELECT 1 FROM loop_tasks WHERE loop_id = %s AND attempt = %s)
            """, (attempt, loop_id, experiment, run, attempt, loop_id, attempt)).rowcount == 1

    def record_run_id(self, owner: str, loop_id: str, experiment: int, run: int, kitaru_id: str) -> bool:
        try:
            with self._connect() as connection:
                if _lock_running_loop(connection, owner, loop_id) is None:
                    return False
                return connection.execute("""
                    UPDATE runs SET run_id = %s
                    WHERE loop_id = %s AND experiment_number = %s AND number = %s
                      AND (run_id IS NULL OR run_id = %s)
                """, (kitaru_id, loop_id, experiment, run, kitaru_id)).rowcount == 1
        except psycopg.errors.UniqueViolation as error:
            if error.diag.constraint_name != "runs_kitaru_run_id_key":
                raise
            return False

    def record_provisional(self, owner: str, loop_id: str, experiment: int, run: int, sessions: list[dict]) -> bool:
        with self._connect() as connection:
            # The lock is on a Loop that is running, so the end of the Loop cannot clear the value before this write.
            if _lock_running_loop(connection, owner, loop_id) is None:
                return False
            return connection.execute("""
                UPDATE runs SET provisional = %s
                WHERE loop_id = %s AND experiment_number = %s AND number = %s AND result IS NULL
            """, (_jsonb(sessions), loop_id, experiment, run)).rowcount == 1

    def collect_run(self, owner: str, loop_id: str, experiment: int, run: int, result: dict,
                    collected_at: datetime, *, needs_change: bool, unused_evaluators: list[dict] = (),
                    remove_unused: bool = False, experiment_state: str = "running",
                    control_resolution: dict | None = None) -> bool:
        with self._connect() as connection:
            if _lock_running_loop(connection, owner, loop_id) is None:
                return False
            summary = dict(result)
            evidence = summary.pop("rows")
            updated = connection.execute("""
                UPDATE runs SET result = %s, evidence = %s, collected_at = %s, provisional = NULL
                WHERE loop_id = %s AND experiment_number = %s AND number = %s
                  AND run_id = %s AND collected_at IS NULL
            """, (_jsonb(summary), _jsonb(evidence), collected_at, loop_id, experiment, run, summary["run_id"])
            ).rowcount == 1
            if updated:
                connection.execute("""
                    UPDATE loops SET waiting_since = %s, preflight = preflight || %s, updated_at = now() WHERE id = %s
                """, (collected_at if needs_change else None,
                      _jsonb((control_resolution or {})
                             | ({"removed_evaluators": list(unused_evaluators)} if unused_evaluators else {})),
                      loop_id))
                connection.execute("""
                    UPDATE run_workers SET worker_token = NULL
                    WHERE loop_id = %s AND experiment_number = %s AND run_number = %s
                """, (loop_id, experiment, run))
                if remove_unused and unused_evaluators:
                    _remove_evaluators(connection, loop_id, [item["evaluator"] for item in unused_evaluators])
                connection.execute("""
                    UPDATE experiments SET state = %s WHERE loop_id = %s AND number = %s
                """, (experiment_state, loop_id, experiment))
            return updated

    def transition(self, owner: str, loop_id: str, from_statuses: tuple[str, ...], to_status: str,
                   outcome: str, reason: str | None = None) -> bool:
        """Commit the terminal pair if the Loop is still at an expected status."""
        validate_transition(to_status, outcome)
        with self._connect() as connection:
            ended = connection.execute("""
                UPDATE loops SET status = %s, outcome = %s, reason = %s,
                                 waiting_since = NULL, pending_change = NULL, updated_at = now()
                WHERE id = %s AND owner_account_id = %s AND status = 'running' AND status = ANY(%s)
            """, (to_status, outcome, reason, loop_id, owner, list(from_statuses))).rowcount == 1
            if ended:
                # No Run of an ended Loop is open, so no Loop task needs a token.
                connection.execute("UPDATE run_workers SET worker_token = NULL WHERE loop_id = %s", (loop_id,))
                # A Run of an ended Loop gets no result, so its Provisional results would never be replaced.
                connection.execute("UPDATE runs SET provisional = NULL WHERE loop_id = %s", (loop_id,))
            return ended

    def add_run_worker(self, owner: str, loop_id: str, experiment: int, run: int, worker: RunWorker) -> bool:
        with self._connect() as connection:
            if _lock_running_loop(connection, owner, loop_id) is None:
                return False
            run_key = (loop_id, experiment, run)
            is_open = connection.execute("""
                SELECT 1 FROM runs
                WHERE loop_id = %s AND experiment_number = %s AND number = %s
                  AND run_id IS NOT NULL AND collected_at IS NULL
            """, run_key).fetchone() is not None
            if not is_open:
                return False
            added = connection.execute("""
                INSERT INTO run_workers (loop_id, experiment_number, run_number, job_id,
                                         worker_id, worker_token, token_expires_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT DO NOTHING
            """, (*run_key, worker.job_id, worker.worker_id, worker.token, worker.token_expires_at)).rowcount == 1
            if added:
                connection.execute("""
                    UPDATE runs SET deadline_at = coalesce(deadline_at, %s)
                    WHERE loop_id = %s AND experiment_number = %s AND number = %s
                """, (worker.token_expires_at, *run_key))
            return added

    def run_workers(self, owner: str, loop_id: str, experiment: int, run: int) -> list[dict]:
        with self._connect() as connection:
            return connection.execute("""
                SELECT job_id, worker_id, worker_token IS NOT NULL AS has_token, token_expires_at, worker_deleted_at
                FROM run_workers JOIN loops ON loops.id = run_workers.loop_id
                WHERE loops.owner_account_id = %s AND loop_id = %s AND experiment_number = %s AND run_number = %s
                ORDER BY job_id
            """, (owner, loop_id, experiment, run)).fetchall()

    def workers_to_delete(self, owner: str, loop_id: str) -> list[dict]:
        with self._connect() as connection:
            return connection.execute("""
                SELECT workers.experiment_number, workers.run_number, workers.job_id, workers.worker_id
                FROM run_workers AS workers
                JOIN loops ON loops.id = workers.loop_id
                JOIN runs ON runs.loop_id = workers.loop_id AND runs.experiment_number = workers.experiment_number
                    AND runs.number = workers.run_number
                WHERE loops.owner_account_id = %s AND workers.loop_id = %s
                  AND workers.worker_id IS NOT NULL AND workers.worker_deleted_at IS NULL
                  AND (runs.collected_at IS NOT NULL OR loops.status <> 'running')
                ORDER BY workers.experiment_number, workers.run_number, workers.job_id
            """, (owner, loop_id)).fetchall()

    def record_worker_deleted(self, owner: str, loop_id: str, experiment: int, run: int, job_id: str,
                              deleted_at: datetime) -> bool:
        with self._connect() as connection:
            return connection.execute("""
                UPDATE run_workers SET worker_deleted_at = %s, worker_token = NULL
                FROM loops
                WHERE loops.id = run_workers.loop_id AND loops.owner_account_id = %s AND loop_id = %s
                  AND experiment_number = %s AND run_number = %s AND job_id = %s AND worker_deleted_at IS NULL
            """, (deleted_at, owner, loop_id, experiment, run, job_id)).rowcount == 1

    def add_loop_task(self, owner: str, loop_id: str, secret_hash: str, *,
                      experiment: int | None = None, run: int | None = None) -> int | None:
        with self._connect() as connection:
            # The lock on the Loop gives each Loop task of the Loop a different attempt.
            if _lock_running_loop(connection, owner, loop_id) is None:
                return None
            return connection.execute("""
                INSERT INTO loop_tasks (loop_id, attempt, secret_hash, experiment_number, run_number)
                SELECT %s, coalesce(max(attempt), 0) + 1, %s, %s, %s FROM loop_tasks WHERE loop_id = %s
                RETURNING attempt
            """, (loop_id, secret_hash, experiment, run, loop_id)).fetchone()["attempt"]

    def end_loop_task(self, loop_id: str, attempt: int, state: str, stop_reason: str | None = None, *,
                      terminal_failure: bool = False) -> bool:
        validate_task_end(state)
        with self._connect() as connection:
            return connection.execute("""
                UPDATE loop_tasks SET state = %s, stop_reason = %s, terminal_failure = %s, secret_retained = false
                WHERE loop_id = %s AND attempt = %s AND (state = ANY(%s) OR secret_retained)
            """, (state, stop_reason, terminal_failure, loop_id, attempt, list(LIVE_TASK_STATES))).rowcount == 1

    def latest_loop_task(self, loop_id: str) -> dict | None:
        with self._connect() as connection:
            return _newest_task(connection, loop_id, lock=False)[0]

    def observe_loop_task(self, loop_id: str, attempt: int, last_poll_at: datetime | None, state: str,
                          reason: str, *, terminal_failure: bool = False, details: dict | None = None) -> bool:
        validate_task_end(state)
        with self._connect() as connection:
            task, status = _newest_task(connection, loop_id, lock=True)
            if (status != "running" or task is None or task["attempt"] != attempt
                    or task["state"] not in LIVE_TASK_STATES
                    or (not terminal_failure and task["last_poll_at"] != last_poll_at)):
                return False
            # Keep authentication until replacement or settled cancellation, but give no more Assignments.
            connection.execute("""
                UPDATE loop_tasks SET state = %s, stop_reason = %s, terminal_failure = %s, failure_details = %s, secret_retained = true
                WHERE loop_id = %s AND attempt = %s
            """, (state, reason, terminal_failure, _jsonb(details) if details is not None else None, loop_id, attempt))
            return True

    def list_loop_tasks(self, loop_id: str) -> list[dict]:
        with self._connect() as connection:
            return list(connection.execute(
                "SELECT * FROM loop_tasks WHERE loop_id = %s ORDER BY attempt", (loop_id,),
            ))

    def record_loop_task_arns(self, loop_id: str, attempt: int, *, task_definition_arn: str | None = None,
                              task_arn: str | None = None, supervisor_precheck: bool | None = None) -> bool:
        with self._connect() as connection:
            return connection.execute("""
                UPDATE loop_tasks SET task_definition_arn = coalesce(%s, task_definition_arn),
                                      task_arn = coalesce(%s, task_arn),
                                      supervisor_precheck = coalesce(%s, supervisor_precheck)
                WHERE loop_id = %s AND attempt = %s
            """, (task_definition_arn, task_arn, supervisor_precheck, loop_id, attempt)).rowcount == 1

    def accepts_loop_task(self, loop_id: str, secret_hash: str) -> bool:
        with self._connect() as connection:
            return task_accepts(*_newest_task(connection, loop_id, lock=False), secret_hash)

    def record_poll(self, loop_id: str, secret_hash: str, contract_version: int, polled_at: datetime, *,
                    last: bool = False, refused_reason: str | None = None) -> PollResult | None:
        with self._connect() as connection:
            task, loop_status = _newest_task(connection, loop_id, lock=True)
            if not task_accepts(task, loop_status, secret_hash):
                return None
            key = (loop_id, task["attempt"])
            if task["secret_retained"]:
                return PollResult()
            if refused_reason is not None:
                connection.execute("""
                    UPDATE loop_tasks SET state = 'failed_start', contract_version = %s, stop_reason = %s, terminal_failure = true, secret_retained = true
                    WHERE loop_id = %s AND attempt = %s
                """, (contract_version, refused_reason, *key))
                return PollResult()
            connection.execute("""
                UPDATE loop_tasks SET state = %s, contract_version = %s, last_poll_at = %s,
                                      first_poll_at = coalesce(first_poll_at, %s)
                WHERE loop_id = %s AND attempt = %s
            """, ("exited" if last else "alive", contract_version, polled_at, polled_at, *key))
            if last:
                return PollResult()
            run = connection.execute("""
                SELECT experiment_number, number, run_id, collected_at, deadline_at FROM runs
                WHERE loop_id = %s ORDER BY experiment_number DESC, number DESC LIMIT 1
            """, (loop_id,)).fetchone()
            if not run_is_open(run, polled_at):
                return PollResult()
            workers = connection.execute("""
                SELECT job_id, worker_id, worker_token FROM run_workers
                WHERE loop_id = %s AND experiment_number = %s AND run_number = %s AND worker_token IS NOT NULL
                ORDER BY job_id
            """, (loop_id, run["experiment_number"], run["number"])).fetchall()
            return PollResult(run["deadline_at"], tuple({"run_id": run["run_id"], **worker} for worker in workers))
