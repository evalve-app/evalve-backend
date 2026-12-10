"""The Kitaru calls of the backend. Each call uses the caller's credential.

The credential is an Authorization header, or the dashboard session cookie with its CSRF token.
It is passed through for one request and is never stored or logged. Bodies are never logged
either: a log line names only the method and the HTTP status. Kitaru fingerprints the raw body bytes
of a request with an Idempotency-Key, so every body is written by one canonical serializer.
"""

from __future__ import annotations

import json
import logging
from base64 import urlsafe_b64decode
from collections.abc import AsyncIterator
from uuid import UUID

import httpx

from evalve_backend.auth import ACCOUNT_PATH, Credential

logger = logging.getLogger(__name__)

PAGE_SIZE = 500
IN_PROGRESS = "still in progress"
# What a worker of a Loop task reports as its runtime. Kitaru stores the text and does not read it.
WORKER_PLATFORM = "fargate"


class KitaruTransient(Exception):
    """Kitaru could not answer now. The same call can succeed later."""


class KitaruMalformedResponse(KitaruTransient):
    """Kitaru returned a success response that does not match its API contract."""


class KitaruForbidden(KitaruTransient):
    """Kitaru denied this credential access to the requested resource."""


class KitaruRejected(Exception):
    """Kitaru refused the call. Repeating it gives the same answer."""

    def __init__(self, status: int, detail: str, request: str = ""):
        super().__init__(f"Kitaru refused the request (HTTP {status}): {detail}")
        self.status = status
        self.detail = detail
        # The method and the route template, for example "POST /experiments/{id}/runs". It has no IDs.
        self.request = request

    def describe(self) -> str:
        """The text for a Loop's reason, which every account can read."""
        where = f"{self.request}, " if self.request else ""
        return f"{where}HTTP {self.status}: {self.detail}"


class KitaruNotFound(KitaruRejected):
    """The resource does not exist, or no longer exists."""


class KitaruConflict(KitaruRejected):
    """A 409 that is not an idempotency key still in progress, for example a duplicate name."""


def canonical(body: dict) -> bytes:
    """Sorted keys, compact separators, UTF-8. The same stored values always give the same bytes."""
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def condition(field: str, value: str | bool) -> dict:
    return {"field": field, "op": "eq", "value": value}


def _validation_errors(detail: list) -> str:
    """The field and the message of each validation error that Kitaru (FastAPI) returned for a 422.

    An error object can also hold `input` and `ctx`, which repeat what the caller sent, for example a
    system prompt. Those never go into the text.
    """
    errors = []
    for item in detail:
        message = item.get("msg") if isinstance(item, dict) else None
        if not isinstance(message, str) or not message:
            continue
        location = item.get("loc")
        field = ".".join(str(part) for part in location) if isinstance(location, list) else ""
        errors.append(f"{field}: {message}" if field else message)
    return "; ".join(errors)


def _detail(response: httpx.Response) -> str:
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        detail = None
    if isinstance(detail, list):
        detail = _validation_errors(detail)
    if not isinstance(detail, str) or not detail:
        detail = "no details"
    # The detail can end up in a Loop's reason, which every account can read. Keep it short.
    return detail[:300]


def _route(method: str, path: str) -> str:
    """The method and the route template of a call. Each path segment with a digit is an ID."""
    segments = path.removeprefix("/api/v1").split("/")
    return f"{method} " + "/".join("{id}" if any(ch.isdigit() for ch in s) else s for s in segments)


class KitaruApi:
    """The Kitaru REST calls that a Loop needs, made with one caller's credential."""

    def __init__(self, client: httpx.AsyncClient, credential: Credential):
        self._client = client
        self._credential = credential

    def __repr__(self) -> str:
        return "KitaruApi()"

    async def _send(self, method: str, path: str, *, params: dict | None = None, body: dict | None = None,
                    idempotency_key: str | None = None) -> dict:
        headers = dict(self._credential.headers)
        content = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            content = canonical(body)
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        try:
            response = await self._client.request(method, path, params=params, content=content, headers=headers)
        except httpx.HTTPError as error:
            # An httpx error can carry the request and its headers. Log the kind only.
            logger.warning("Kitaru did not answer a %s request (%s).", method, type(error).__name__)
            raise KitaruTransient from None
        status = response.status_code
        if status == 204:
            # A delete answers with no body.
            return {}
        if 200 <= status < 300:
            try:
                return response.json()
            except ValueError:
                logger.warning("Kitaru answered a %s request with a body that is not JSON.", method)
                raise KitaruMalformedResponse from None
        logger.warning("Kitaru answered a %s request with HTTP %d.", method, status)
        if status == 403:
            raise KitaruForbidden
        detail = _detail(response)
        # 401 and 403: the caller's credential stopped working during the step. That is not a fault
        # of the Loop, so the caller tries again after signing in. 408 and 429 come from a proxy.
        if status >= 500 or status in (401, 408, 429) or (status == 409 and IN_PROGRESS in detail):
            raise KitaruTransient
        request = _route(method, path)
        if status == 404:
            raise KitaruNotFound(status, detail, request)
        if status == 409:
            raise KitaruConflict(status, detail, request)
        raise KitaruRejected(status, detail, request)

    async def _get(self, path: str, params: dict | None = None) -> dict:
        return await self._send("GET", path, params=params)

    async def _list(self, path: str, filter: dict | None = None, **extra) -> list[dict]:
        return [item async for page in self._list_pages(path, filter, **extra) for item in page]

    async def _list_pages(self, path: str, filter: dict | None = None, **extra) -> AsyncIterator[list[dict]]:
        cursor = None
        while True:
            params = {"size": PAGE_SIZE, **extra}
            if filter is not None:
                params["filter"] = json.dumps(filter, sort_keys=True, separators=(",", ":"))
            if cursor:
                params["cursor"] = cursor
            page = await self._get(path, params)
            if not isinstance(page, dict) or not isinstance(page.get("items"), list):
                raise KitaruMalformedResponse
            yield page["items"]
            cursor = page.get("next_cursor")
            if cursor is not None and not isinstance(cursor, str):
                raise KitaruMalformedResponse
            if not cursor:
                return

    # Setup reads, for the preflight.

    async def get_cohort_version(self, cohort_version_id: str) -> dict:
        return await self._get(f"/api/v1/cohort-versions/{cohort_version_id}")

    async def get_cohort(self, cohort_id: str) -> dict:
        return await self._get(f"/api/v1/cohorts/{cohort_id}")

    async def list_cohort_sessions(self, cohort_version_id: str) -> list[dict]:
        return await self._list("/api/v1/sessions", condition("cohort_version_id", cohort_version_id))

    async def get_agent(self, agent_id: str) -> dict:
        return await self._get(f"/api/v1/agents/{agent_id}")

    async def list_agent_versions(self, agent_id: str) -> list[dict]:
        return await self._list(f"/api/v1/agents/{agent_id}/versions")

    async def get_agent_version(self, agent_version_id: str) -> dict:
        return await self._get(f"/api/v1/agent-versions/{agent_version_id}")

    async def get_secret_metadata(self, secret_id: str) -> dict:
        """The default Kitaru response omits the secret values."""
        return await self._get(f"/api/v1/secrets/{secret_id}")

    async def find_evaluator(self, name: str) -> dict | None:
        """Evaluator names are unique on the whole server, so there is at most one."""
        found = await self._list("/api/v1/evaluators", condition("name", name))
        return found[0] if found else None

    async def get_evaluator_version(self, evaluator_id: str, version: int) -> dict:
        return await self._get(f"/api/v1/evaluators/{evaluator_id}/versions/{version}")

    async def get_connection(self, connection_id: str) -> dict:
        return await self._get(f"/api/v1/connections/{connection_id}")

    async def find_default_connection(self, provider: str) -> dict | None:
        """Kitaru keeps at most one default connection for each provider."""
        found = await self._list("/api/v1/connections", {"and": [condition("provider", provider),
                                                                 condition("default", True)]})
        return found[0] if found else None

    # Experiments and runs.

    async def create_experiment(self, body: dict, idempotency_key: str) -> dict:
        return await self._send("POST", "/api/v1/experiments", body=body, idempotency_key=idempotency_key)

    async def find_experiment(self, agent_id: str, name: str) -> dict | None:
        """Experiment names are unique per agent, so the lookup filters on both."""
        found = await self._list("/api/v1/experiments", {"and": [condition("agent_id", agent_id), condition("name", name)]})
        return found[0] if found else None

    async def get_experiment(self, experiment_id: str) -> dict:
        return await self._get(f"/api/v1/experiments/{experiment_id}")

    async def start_run(self, experiment_id: str, body: dict, idempotency_key: str) -> dict:
        return await self._send("POST", f"/api/v1/experiments/{experiment_id}/runs", body=body,
                                idempotency_key=idempotency_key)

    async def get_run(self, run_id: str) -> dict:
        return await self._get(f"/api/v1/experiment-runs/{run_id}")

    async def list_runs(self, experiment_id: str) -> list[dict]:
        return await self._list("/api/v1/experiment-runs", condition("experiment_id", experiment_id))

    async def cancel_run(self, run_id: str) -> dict:
        return await self._send("POST", f"/api/v1/experiment-runs/{run_id}/cancel")

    # The workers of one run. A worker token is in the reply of a registration and nowhere else.

    async def list_run_jobs(self, run_id: str) -> list[dict]:
        """The jobs of a run. Kitaru makes one job for each session inside the start call."""
        return await self._list(f"/api/v1/experiment-runs/{run_id}/jobs")

    async def register_worker(self, name: str, job_id: str) -> dict:
        """Register a worker that claims only the agent task and the evaluator tasks of one job.

        The reply has `worker` (with its `id`), `token` and `token_expires_at`. Kitaru makes a new
        worker for each call, so a call that is sent again leaves two workers.
        """
        scope = {"claims": [{"kind": "agent"}, {"kind": "evaluator"}], "job_id": job_id}
        return await self._send("POST", "/api/v1/workers", body={
            "name": name, "scope": scope, "runtime": {"platform": WORKER_PLATFORM},
        })

    async def delete_worker(self, worker_id: str) -> None:
        await self._send("DELETE", f"/api/v1/workers/{worker_id}")

    async def list_workers(self) -> list[dict]:
        """The live workers of the server, each page. Kitaru leaves out a worker past its liveness
        window, and it does not filter by account: a caller sees the workers of every account.

        A worker has `name`, `owner_id`, `runtime.platform` and `scope`: `claims` (each a `kind` and an
        `agent_version_id`, None for every agent version), `selectors` and `job_id`.
        """
        return await self._list("/api/v1/workers")

    async def list_tasks(self, job_id: str, kind: str | None = None) -> list[dict]:
        """The tasks of one job, each page. The agent task and the evaluator tasks of one Replay have
        the same job. A task has `kind`, `status` and `worker_id`: the worker of its last attempt."""
        of_job = condition("job_id", job_id)
        return await self._list("/api/v1/tasks", of_job if kind is None else {"and": [of_job, condition("kind", kind)]})

    async def _metering_list(self, path: str, filter: dict | None = None) -> tuple[list[dict], bool]:
        """Keep confirmed pages on a permanent lookup failure. Temporary failures retry collection."""
        rows = []
        try:
            async for page in self._list_pages(path, filter):
                rows.extend(page)
        except (KitaruForbidden, KitaruMalformedResponse, KitaruRejected):
            return rows, True
        return rows, False

    async def _evaluator_tasks(self, field: str, ids: list[str]) -> tuple[list[dict], bool]:
        tasks = []
        incomplete = False
        for index in range(0, len(ids), 100):
            batch = ids[index:index + 100]
            selector = {"field": field, "op": "in", "value": batch}
            if field == "job_id":
                selector = {"and": [selector, condition("kind", "evaluator")]}
            rows, missing_page = await self._metering_list("/api/v1/tasks", selector)
            incomplete |= missing_page
            for row in rows:
                kind = row.get("kind") if isinstance(row, dict) else None
                if not isinstance(kind, str) or not kind:
                    incomplete = True
                    continue
                if kind != "evaluator":
                    continue
                task_id, attempt = row.get("id"), row.get("attempt")
                if (not isinstance(task_id, str) or not task_id or type(attempt) is not int
                        or attempt < 0 or row.get(field) not in batch):
                    incomplete = True
                    continue
                tasks.append(row)
        return tasks, incomplete

    async def list_run_evaluator_tasks(self, run_id: str) -> tuple[list[dict], bool]:
        """Return verified Run tasks, including tasks without verdicts, and whether the list is incomplete."""
        jobs, missing_page = await self._metering_list(f"/api/v1/experiment-runs/{run_id}/jobs")
        job_ids = [job["id"] for job in jobs if isinstance(job, dict) and isinstance(job.get("id"), str) and job["id"]]
        tasks, missing_tasks = await self._evaluator_tasks("job_id", job_ids)
        return tasks, missing_page or len(job_ids) != len(jobs) or missing_tasks

    async def verify_evaluator_task(self, task_id: UUID) -> int:
        """Return the verified evaluator task attempt for this credential."""
        headers = dict(self._credential.headers)
        try:
            # The task GET also accepts accounts, including the anonymous account of auth=none.
            # Stock Kitaru uses distinct account-route denials for task and worker credentials.
            account = await self._client.get(ACCOUNT_PATH, headers=headers)
            if account.status_code in (200, 401):
                raise KitaruForbidden
            if account.status_code != 403:
                raise KitaruTransient
            denial = _detail(account)
            if denial != "Task credentials are not accepted on this route.":
                if denial != "Worker credentials are not accepted on this route.":
                    logger.warning("Kitaru returned an unexpected account denial while verifying a Judge usage report.")
                raise KitaruForbidden
            task = await self._client.get(f"/api/v1/tasks/{task_id}", headers=headers)
            if task.status_code in (401, 403, 404):
                raise KitaruForbidden
            if task.status_code != 200:
                raise KitaruTransient
            data = task.json()
        except (httpx.HTTPError, ValueError):
            raise KitaruTransient from None
        if not isinstance(data, dict) or data.get("id") != str(task_id):
            raise KitaruTransient
        if data.get("kind") != "evaluator":
            raise KitaruForbidden
        attempt = data.get("attempt")
        if type(attempt) is not int or attempt < 1:
            raise KitaruTransient

        # Kitaru has authenticated this exact token and authorized it for the requested ID.
        # Its task GET allows a superseded attempt, so compare the verified token's claim.
        try:
            _, payload, _ = headers["Authorization"].split()[1].split(".")
            claims = json.loads(urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        except (ValueError, IndexError):
            raise KitaruForbidden from None
        if not isinstance(claims, dict) or claims.get("attempt") != attempt:
            raise KitaruForbidden
        return attempt

    async def evaluator_attempts(self, task_ids: set[str]) -> dict[str, int]:
        """Return confirmed attempts. Collection estimates the requested tasks missing from this mapping."""
        tasks, _ = await self._evaluator_tasks("id", sorted(task_ids))
        return {task["id"]: task["attempt"] for task in tasks}

    # The evidence of one run.

    async def list_replays(self, run_id: str) -> list[dict]:
        return await self._list("/api/v1/replays", condition("experiment_run_id", run_id))

    async def list_evaluations(self, run_id: str) -> list[dict]:
        return await self._list("/api/v1/evaluations", condition("experiment_run_id", run_id))

    async def list_result_sessions(self, run_id: str) -> list[dict]:
        """One paged call for every result session of the run, with `cost`. Baseline sessions stay out.
        A session list leaves out `inputs` and `outputs` unless asked, and `outputs` is the reply."""
        return await self._list("/api/v1/sessions", condition("experiment_run_id", run_id), include_payloads="true")

    async def list_session_nodes(self, session_id: str) -> list[dict]:
        """List recorded nodes with the inputs needed to read system prompts."""
        return await self._list(f"/api/v1/sessions/{session_id}/nodes", include_payloads="true")

    async def list_llm_call_nodes(self, session_id: str) -> list[dict]:
        return await self._list(f"/api/v1/sessions/{session_id}/nodes", condition("node_type", "llm_call"))
