"""Versioned migrations for Evalve's own PostgreSQL database."""

import psycopg

from evalve_backend.database import connection_options
from evalve_backend.settings import Settings

# The two-integer advisory lock namespace is separate from one-bigint Loop locks.
_MIGRATION_LOCK = (0x4556414C, 0x56454442)

MIGRATIONS = (
    (1, """
        CREATE TABLE loops (
            id text PRIMARY KEY,
            owner_account_id text NOT NULL,
            name text NOT NULL,
            slug text NOT NULL,
            agent_id text NOT NULL,
            status text NOT NULL DEFAULT 'running',
            outcome text,
            reason text,
            config jsonb NOT NULL,
            preflight jsonb NOT NULL,
            pending_change jsonb,
            waiting_since timestamptz,
            idempotency_key text NOT NULL,
            request_hash text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (owner_account_id, idempotency_key),
            CHECK (
                (status = 'running' AND outcome IS NULL)
                OR (outcome IS NOT NULL AND (
                    (status = 'completed' AND outcome IN (
                        'passed', 'already_passing', 'max_runs', 'budget_reached', 'stopped_idle'
                    ))
                    OR (status = 'cancelled' AND outcome = 'stopped_by_user')
                    OR (status = 'failed' AND outcome = 'error')
                ))
            )
        );
        CREATE UNIQUE INDEX loops_active_agent_slug ON loops (agent_id, slug)
            WHERE status = 'running';
        CREATE INDEX loops_owner_created ON loops (owner_account_id, created_at DESC, id DESC);

        CREATE TABLE experiments (
            loop_id text NOT NULL REFERENCES loops (id),
            number integer NOT NULL CHECK (number >= 0),
            name text NOT NULL,
            override jsonb NOT NULL,
            change text NOT NULL,
            experiment_id text,
            PRIMARY KEY (loop_id, number)
        );

        CREATE TABLE runs (
            loop_id text NOT NULL,
            experiment_number integer NOT NULL,
            number integer NOT NULL CHECK (number > 0),
            estimated_cost_usd numeric NOT NULL CHECK (
                estimated_cost_usd >= 0 AND estimated_cost_usd < 'Infinity'::numeric
            ),
            cohort_version_id text NOT NULL,
            agent_version_id text NOT NULL,
            submit_started_at timestamptz NOT NULL,
            run_id text CONSTRAINT runs_kitaru_run_id_key UNIQUE,
            result jsonb,
            evidence jsonb,
            collected_at timestamptz,
            PRIMARY KEY (loop_id, experiment_number, number),
            FOREIGN KEY (loop_id, experiment_number) REFERENCES experiments (loop_id, number),
            CHECK (
                (result IS NULL AND evidence IS NULL AND collected_at IS NULL)
                OR (run_id IS NOT NULL AND result IS NOT NULL AND evidence IS NOT NULL AND collected_at IS NOT NULL)
            )
        );
    """),
    (2, """
        CREATE INDEX loops_created ON loops (created_at DESC, id DESC);
    """),
    # When the latest start request of a Run was sent. A retry sends a new one after submit_started_at.
    (3, """
        ALTER TABLE runs ADD COLUMN start_sent_at timestamptz;
    """),
    # One row for each Loop task of a Loop, and one row for each job of a Run. The secret of a
    # Loop task is valid only on the newest row of its Loop, while the state is starting or alive.
    # The backend stores the hash of the secret, never the secret. It stores the worker tokens of
    # the open Run in plain form, because a Loop task needs them. The pilot accepts this.
    (4, """
        CREATE TABLE loop_tasks (
            loop_id text NOT NULL REFERENCES loops (id),
            attempt integer NOT NULL CHECK (attempt > 0),
            secret_hash text NOT NULL,
            state text NOT NULL DEFAULT 'starting'
                CHECK (state IN ('starting', 'alive', 'exited', 'stopped', 'failed_start')),
            task_arn text,
            task_definition_arn text,
            created_at timestamptz NOT NULL DEFAULT now(),
            first_poll_at timestamptz,
            last_poll_at timestamptz,
            contract_version integer,
            stop_reason text,
            experiment_number integer,
            run_number integer,
            PRIMARY KEY (loop_id, attempt),
            FOREIGN KEY (loop_id, experiment_number, run_number)
                REFERENCES runs (loop_id, experiment_number, number)
        );

        CREATE TABLE run_workers (
            loop_id text NOT NULL,
            experiment_number integer NOT NULL,
            run_number integer NOT NULL,
            job_id text NOT NULL,
            worker_id text,
            worker_token text,
            token_expires_at timestamptz,
            worker_deleted_at timestamptz,
            PRIMARY KEY (loop_id, experiment_number, run_number, job_id),
            FOREIGN KEY (loop_id, experiment_number, run_number)
                REFERENCES runs (loop_id, experiment_number, number)
        );

        ALTER TABLE runs ADD COLUMN deadline_at timestamptz;
    """),
    (5, """
        ALTER TABLE runs ADD COLUMN loop_task_start_attempt integer;
        ALTER TABLE runs ADD COLUMN interruption_reason text;
        ALTER TABLE runs ADD CONSTRAINT runs_initial_loop_task
            FOREIGN KEY (loop_id, loop_task_start_attempt) REFERENCES loop_tasks (loop_id, attempt);
        ALTER TABLE loop_tasks ADD COLUMN terminal_failure boolean NOT NULL DEFAULT false;
        ALTER TABLE loop_tasks ADD COLUMN supervisor_precheck boolean NOT NULL DEFAULT false;
        ALTER TABLE loop_tasks ADD COLUMN failure_details jsonb;
        ALTER TABLE loop_tasks ADD COLUMN secret_retained boolean NOT NULL DEFAULT false;
        -- sc-283 associates replacement tasks with their open Run, but not its initial task.
        -- Step timestamps precede the AWS launch, so they cannot identify the initial task.
        UPDATE runs r SET loop_task_start_attempt = (
            SELECT t.attempt FROM loop_tasks t
            WHERE t.loop_id = r.loop_id AND t.attempt <= coalesce(
                (SELECT min(replacement.attempt) - 1 FROM loop_tasks replacement
                 WHERE replacement.loop_id = r.loop_id AND replacement.experiment_number = r.experiment_number
                   AND replacement.run_number = r.number),
                (SELECT max(latest.attempt) FROM loop_tasks latest WHERE latest.loop_id = r.loop_id)
            ) ORDER BY t.attempt DESC LIMIT 1
        ) WHERE r.run_id IS NOT NULL AND r.result IS NULL;
    """),
    # The Loop rules of ADR 0010, released as one version (sc-632). It converts no stored Loop: the deployment
    # is built new after the release. On a database with a Loop of the earlier rules, the new CHECK can fail.
    (6, """
        ALTER TABLE loops DROP CONSTRAINT loops_check;
        ALTER TABLE loops ADD CONSTRAINT loops_check CHECK (
            (status = 'running' AND outcome IS NULL)
            OR (outcome IS NOT NULL AND (
                (status = 'completed' AND outcome IN (
                    'passed', 'already_passing', 'max_experiments', 'budget_reached'
                ))
                OR (status = 'cancelled' AND outcome IN ('stopped_by_user', 'stopped_idle'))
                OR (status = 'failed' AND outcome = 'error')
            ))
        );
        -- The mean of an Experiment comes from the verdicts of its Runs, so only the state is stored.
        -- `incomplete`: two incomplete Runs in a row ended an Experiment after the Control Experiment.
        ALTER TABLE experiments ADD COLUMN state text NOT NULL DEFAULT 'running'
            CHECK (state IN ('running', 'complete', 'incomplete', 'confirming', 'passed', 'not_passed'));
        ALTER TABLE experiments ADD COLUMN base_experiment integer;
        ALTER TABLE experiments ADD COLUMN proposed_edit jsonb;
        ALTER TABLE experiments ADD COLUMN proposed_estimate_usd numeric;
        ALTER TABLE experiments ADD CONSTRAINT experiments_earlier_base
            CHECK (base_experiment >= 0 AND base_experiment < number);
        ALTER TABLE experiments ADD CONSTRAINT experiments_base
            FOREIGN KEY (loop_id, base_experiment) REFERENCES experiments (loop_id, number);
    """),
    # The column holds the report of the coding agent of the Loop owner on the Draft PR (ADR 0011, sc-678).
    # It is NULL until a report arrives.
    (7, """
        ALTER TABLE loops ADD COLUMN draft_pr jsonb;
    """),
    (8, """
        ALTER TABLE loops ADD COLUMN task_size jsonb;
    """),
    (9, """
        CREATE TABLE model_catalog_attempts (
            number bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            agent_version_id uuid NOT NULL,
            request_id uuid NOT NULL,
            owner_account_id text NOT NULL,
            run_spec_fingerprint text NOT NULL,
            binding_revisions jsonb,
            started_at timestamptz NOT NULL,
            result_hash text,
            UNIQUE (agent_version_id, request_id),
            UNIQUE (agent_version_id, number)
        );
        CREATE INDEX model_catalog_attempts_started_at ON model_catalog_attempts (started_at, number);

        CREATE TABLE model_catalogs (
            agent_version_id uuid PRIMARY KEY,
            attempt_number bigint NOT NULL,
            result jsonb NOT NULL,
            FOREIGN KEY (agent_version_id, attempt_number)
                REFERENCES model_catalog_attempts (agent_version_id, number)
        );
    """),
    (10, """
        CREATE TABLE judge_usage (
            task_id uuid NOT NULL,
            attempt integer NOT NULL CHECK (attempt > 0),
            calls jsonb NOT NULL,
            PRIMARY KEY (task_id, attempt)
        );
    """),
    (11, """
        ALTER TABLE experiments ADD COLUMN base_rationale text;
    """),
    (12, """
        CREATE TABLE replay_chunks (
            loop_id text NOT NULL,
            experiment_number integer NOT NULL,
            run_number integer NOT NULL,
            replay_id text NOT NULL,
            part integer NOT NULL,
            control_run integer NOT NULL,
            revision text NOT NULL,
            total_characters integer NOT NULL,
            content text NOT NULL,
            PRIMARY KEY (loop_id, experiment_number, run_number, replay_id, part),
            FOREIGN KEY (loop_id, experiment_number, run_number)
                REFERENCES runs (loop_id, experiment_number, number) ON DELETE CASCADE
        );
    """),
    (13, """
        ALTER TABLE replay_chunks ADD COLUMN format_version integer NOT NULL DEFAULT 1;
    """),
    (14, """
        ALTER TABLE judge_usage ADD COLUMN reported_at timestamptz;
        ALTER TABLE judge_usage ALTER COLUMN reported_at SET DEFAULT now();
    """),
    (15, """
        ALTER TABLE replay_chunks ADD COLUMN layout_hash text;
    """),
    # A Run that is not collected keeps its Provisional results here (ADR 0014), so that a call
    # that reads nothing from Kitaru can return them. The column is NULL for each other Run.
    (16, """
        ALTER TABLE runs ADD COLUMN provisional jsonb;
    """),
)


def migrate(settings: Settings) -> tuple[int, ...]:
    """Apply missing versions and record them in the same transaction as the DDL."""
    with psycopg.connect(**connection_options(settings, settings.db_name)) as connection:
        connection.execute("SELECT pg_advisory_xact_lock(%s::integer, %s::integer)", _MIGRATION_LOCK)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version integer PRIMARY KEY,
                applied_at timestamptz NOT NULL DEFAULT now()
            )
        """)
        existing = {version for (version,) in connection.execute("SELECT version FROM schema_migrations")}
        applied = []
        for version, statements in MIGRATIONS:
            if version in existing:
                continue
            connection.execute(statements)
            connection.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (version,))
            applied.append(version)
        return tuple(applied)
