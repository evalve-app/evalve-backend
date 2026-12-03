"""The v1 Loop routes. Reads are shared; only the Loop owner moves a Loop.

A Bearer credential of the Loop owner drives the Loop (starts a Run). A dashboard session of the
Loop owner refreshes it: it records a finished Run and applies an end state, and it starts no Run.
The two can set the target of a Loop that waits for one, because that starts no Run.
"""

import base64
from collections.abc import Awaitable, Callable
import json
import re
from asyncio import to_thread
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
from typing import Annotated, Literal, TypeVar
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from evalve_backend import loop_models as models, loop_rules
from evalve_backend.auth import Account, Credential, request_credential, require_account, verify_account
from evalve_backend.kitaru_api import KitaruApi, KitaruRejected, KitaruTransient
from evalve_backend.loop_steps import LoopSteps, PreflightRejected, StepUnavailable
from evalve_backend.preflight import inspect_baseline
from evalve_backend.store import LoopStart, RunPlan, Store
from evalve_backend.task_failures import task_summary


class LoopRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handle = super().get_route_handler()

        async def route(request: Request) -> Response:
            try:
                response = await handle(request)
            except RequestValidationError as error:
                problem = error.errors()[0]
                await self.check_caller(request, problem)
                location = ".".join(str(part) for part in problem["loc"])
                raise HTTPException(422, f"Invalid or missing input at {location}.") from None
            response.headers["Cache-Control"] = "no-store"
            return response

        return route

    async def check_caller(self, request: Request, problem: dict) -> None:
        """Refuse a caller that has no good credential, before it gets a validation error."""
        if problem["type"] == "json_invalid":
            # FastAPI decodes JSON before calling dependencies. Check
            # identity here, too, before returning a validation error.
            await verify_account(request)


def errors(*statuses: int) -> dict:
    responses = {status: {"model": models.ApiError} for status in statuses}
    if 422 in responses:
        # Python versions disagree on this HTTP phrase; the checked-in contract must not.
        responses[422]["description"] = "Unprocessable Entity"
    return responses


router = APIRouter(
    prefix="/v1/loops", tags=["Loops"], route_class=LoopRoute, responses=errors(401, 422, 503),
)


@dataclass(frozen=True)
class Caller:
    account: Account
    credential: Credential = field(repr=False)

    @property
    def id(self) -> str:
        return self.account.id

    @property
    def kind(self) -> Literal["bearer", "session"]:
        return self.credential.kind


ONLY_BEARER_DRIVES = "Only a Bearer credential can start a Run. Use the Evalve MCP."
NOT_WAITING_FOR_TARGET = "The Loop is not waiting for a target. A target is fixed when it is set."


def can_drive(caller: Caller, loop: dict | None) -> bool:
    """True when this caller can start a Run of the Loop: a Bearer credential of the Loop owner.

    `loop` is None for the Loop that the call would start, which the caller would own. Read the
    type of a credential only through this function.
    """
    return caller.kind == "bearer" and (loop is None or loop["owner_account_id"] == caller.id)


def _require_bearer(caller: Caller) -> None:
    """Refuse a dashboard session on a route that starts a Run, before the route does anything."""
    if not can_drive(caller, None):
        raise HTTPException(403, ONLY_BEARER_DRIVES)


def get_caller(request: Request, account: Annotated[Account, Depends(require_account)]) -> Caller:
    # require_account has accepted this credential, so it is not None here.
    return Caller(account, request_credential(request))


def get_store(request: Request) -> Store:
    return request.app.state.loop_store


def get_steps(request: Request) -> LoopSteps | None:
    return request.app.state.loop_steps


SignedIn = Annotated[Caller, Depends(get_caller)]
LoopStore = Annotated[Store, Depends(get_store)]
Steps = Annotated[LoopSteps | None, Depends(get_steps)]
ExperimentNumber = Annotated[int, Path(ge=0)]
RunNumber = Annotated[int, Path(ge=1)]


def _decimal_string(amount: Decimal) -> str:
    if amount.is_zero():
        return "0"
    sign, digits, exponent = amount.as_tuple()
    significant = tuple(map(int, "".join(map(str, digits)).rstrip("0")))
    return str(Decimal((sign, significant, exponent + len(digits) - len(significant))))


def _setup(body: models.StartLoop) -> dict:
    # Serialize only validated fields. Defaults and equivalent money values are
    # identical for retry purposes. Keep list order and preserve prompt text.
    cfg = body.model_dump(mode="json", exclude_none=True)
    cfg["budget_usd"] = _decimal_string(body.budget_usd)
    if body.control_estimate_usd is not None:
        cfg["control_estimate_usd"] = _decimal_string(body.control_estimate_usd)
    if body.target is not None:
        cfg["target"] = _decimal_string(body.target)
    try:
        cfg = loop_rules.validate_config(cfg)
    except loop_rules.ConfigError as error:
        raise HTTPException(422, str(error)) from None
    policies = [("default", cfg["tool_policy"]["default"]), *cfg["tool_policy"]["tools"].items()]
    if cfg["allow_live_tools"] or any(
        policy["type"] == "passthrough" or policy.get("on_miss") == "passthrough" for _tool, policy in policies
    ):
        raise HTTPException(422, "Live tools are disabled for Loops in v1.")
    # An allow-list: a Loop also refuses a type or a scope that a later Kitaru version adds.
    for tool, policy in policies:
        if policy["type"] not in ("static", "history"):
            raise HTTPException(
                422,
                f"A Loop does not permit a tool policy of the type `{policy['type']}`. "
                "The permitted types are `static` and `history`.",
            )
        scope = policy.get("scope")
        if policy["type"] == "history" and scope != "baseline":
            found = "no scope" if scope is None else f"the scope `{scope}`"
            raise HTTPException(
                422,
                "A Loop permits a `history` tool policy only with the scope `baseline`. "
                f"The policy for `{tool}` has {found}.",
            )
    return cfg


def _request_hash(config: dict) -> str:
    try:
        canonical = json.dumps(config, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except ValueError:
        raise HTTPException(422, "Loop settings must contain valid JSON values.") from None
    return sha256(canonical.encode()).hexdigest()


def _execution(steps: LoopSteps | None) -> LoopSteps:
    if steps is None:
        raise HTTPException(503, "Loop execution is unavailable. Try again.")
    return steps


T = TypeVar("T")


async def _step(awaitable: Awaitable[T]) -> T:
    try:
        return await awaitable
    except StepUnavailable:
        raise HTTPException(503, "Kitaru could not finish the Loop request. Try again.") from None


async def _load(store: Store, loop_id: str, *, owner: str | None = None) -> dict:
    loop = await to_thread(store.get_loop, owner, loop_id)
    if loop is None:
        raise HTTPException(404, "Loop not found.")
    return loop


def _choose(loop: dict, *, now: datetime | None = None) -> dict:
    return loop_rules.decide(loop["config"], loop, now, loop["waiting_since"])


def _winner(loop: dict) -> dict | None:
    if loop["outcome"] != "passed":
        return None
    experiment = loop["experiments"][-1]
    report = loop_rules.experiment_report(loop["config"], loop, experiment["number"])
    return {
        "experiment": experiment["number"], "experiment_id": experiment["experiment_id"],
        "override": experiment["override"], "change": experiment["change"],
        "mean": report["mean"], "confirmation_mean": report["confirmation_mean"],
    }


def _totals(loop: dict) -> dict:
    recorded, accounted = loop_rules.accounted_spend(loop)
    return {
        "spend": {"recorded_usd": recorded, "accounted_usd": accounted, "budget_usd": loop["config"]["budget_usd"]},
        "runs": {"used": sum(len(e["runs"]) for e in loop["experiments"]),
                 "max": loop_rules.complete_run_limit(loop["config"])},
        "winner": _winner(loop),
    }


def _failed_cases(run: dict | None) -> list[dict]:
    return [row for row in (run or {}).get("evidence") or [] if row["passed"] is False]


def _baseline_state(loop: dict) -> dict:
    config, preflight = loop["config"], loop["preflight"]
    return {
        **loop, "control_model": preflight.get("control_model") or config.get("control_model"),
        "control_prompt": preflight.get("control_prompt", config.get("control_prompt")),
    }


def _preview(value: models.JsonValue) -> tuple[str | None, bool]:
    if value is None:
        return None, False
    rendered = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return rendered[:models.CHANGE_PREVIEW_LIMIT], len(rendered) > models.CHANGE_PREVIEW_LIMIT


def _sample_preview(row: dict) -> dict:
    input_preview, input_truncated = _preview(row.get("input"))
    reply, reply_truncated = _preview(row["reply"])
    evaluations = {}
    for ref, evaluation in row["evaluations"].items():
        explanation, truncated = _preview(evaluation["explanation"])
        evaluations[ref] = evaluation | {"explanation": explanation, "explanation_truncated": truncated}
    return row | {
        "input": input_preview, "input_truncated": input_truncated,
        "reply": reply, "reply_truncated": reply_truncated, "evaluations": evaluations,
    }


def _override_preview(experiment: dict) -> dict:
    edit = experiment.get("proposed_edit") or experiment["override"]
    return edit | {"system_prompt": edit["system_prompt"][:models.CHANGE_PREVIEW_LIMIT]} if "system_prompt" in edit else edit


async def _change_evidence(store: Store, loop: dict) -> dict:
    config = loop["config"]
    base = loop_rules.experiment_base(config, loop)
    first, _ = loop_rules.run_sets(config, loop, base)
    scores = loop_rules.experiment_scores(loop, base, config["k"], first)
    complete = loop_rules.complete_runs(loop, base)[:len(first)]
    failed_by_session = {}
    passed_by_session = {}
    for run in complete:
        for session in loop_rules.run_sessions(loop, base, run["result"]):
            session_id = session["session_id"]
            if session["result"] == "fail":
                failed_by_session.setdefault(session_id, []).append(run["number"])
            elif session["result"] == "pass":
                passed_by_session.setdefault(session_id, run["number"])

    failed = [session for session in scores["sessions"] if session in failed_by_session][:6]
    passing = [session for session in scores["sessions"] if session in passed_by_session][:3]
    run_numbers = dict.fromkeys([failed_by_session[session][0] for session in failed]
                               + [passed_by_session[session] for session in passing])
    evidence = {}
    for number in run_numbers:
        saved = await to_thread(store.get_run, None, loop["loop_id"], base, number)
        rows = loop_rules.decided_run(loop, base, saved)["evidence"]
        evidence[number] = {row["baseline_session_id"]: row | {"run_number": number} for row in rows}

    state = _baseline_state(loop)
    return {
        "base_experiment": base, **loop_rules.experiment_prompt_model(state, base, state["control_model"]),
        "mean": loop_rules.mean_text(scores["mean"]) if scores["mean"] is not None else None,
        "sessions": [{"session_id": session, **score} for session, score in scores["sessions"].items()],
        "failed_cases": [_sample_preview(evidence[failed_by_session[session][0]][session])
                         | {"failed_runs": len(failed_by_session[session]), "scored_runs": len(first)}
                         for session in failed],
        "passing_cases": [_sample_preview(evidence[passed_by_session[session]][session]) for session in passing],
    }


async def _detail(store: Store, loop: dict, request: Request) -> dict:
    decision = _choose(loop) if loop["status"] == "running" else None
    needs = None
    if decision and decision["action"] == "needs_change":
        since = loop["waiting_since"]
        needs = {
            "experiment": decision["experiment"], "allowed_changes": loop["config"]["allowed_changes"],
            "allowed_models": loop["config"]["allowed_models"],
            "overrides_tried": [_override_preview(e) for e in loop["experiments"] if e["number"] > 0],
            **await _change_evidence(store, loop), "idle_deadline": since + loop_rules.IDLE_LIMIT if since else None,
        }
    target_wait = None
    if decision and decision["action"] == "needs_target":
        scores = loop_rules.experiment_scores(loop, 0, loop["config"]["k"])
        since = loop["waiting_since"]
        target_wait = {
            "control_mean": loop_rules.mean_text(scores["mean"]),
            "sessions": [{"session_id": session, **score} for session, score in scores["sessions"].items()],
            "idle_deadline": since + loop_rules.IDLE_LIMIT if since else None,
        }
    settings = request.app.state.settings
    summary = None
    if settings.executor == "fargate" and settings.fargate is not None:
        tasks = await to_thread(store.list_loop_tasks, loop["loop_id"])
        summary = task_summary(tasks, datetime.now(timezone.utc), settings.fargate.liveness_window_seconds)
    removed = loop["preflight"].get("removed_evaluators", [])
    experiments = [
        experiment | loop_rules.experiment_report(loop["config"], loop, experiment["number"])
        | {"runs": [loop_rules.decided_run(loop, experiment["number"], run) for run in experiment["runs"]]}
        | ({"removed_evaluators": removed} if experiment["number"] == 0 else {})
        for experiment in loop["experiments"]
    ]
    setup = loop["config"]
    checked = loop["preflight"]
    if checked.get("control_prompt") and checked.get("control_model"):
        setup = setup | {"control_prompt": checked["control_prompt"], "control_model": checked["control_model"]}
    best = loop_rules.named_best_experiment(loop["config"], loop, loop["outcome"])
    return {**loop, **_totals(loop), **best, "experiments": experiments, "setup": setup, "next": decision,
            "needs": needs, "needs_target": target_wait, "loop_task": summary}


def _list_item(loop: dict) -> dict:
    """One row of the Loop list, from the same rules as the status call, so the two agree."""
    return {
        **loop, "hypothesis": loop["config"].get("hypothesis"), "experiments": len(loop["experiments"]),
        "spend": _totals(loop)["spend"],
        "next_action": _choose(loop)["action"] if loop["status"] == "running" else None,
    }


def _cursor(item: dict) -> str:
    raw = json.dumps([item["created_at"].isoformat(), item["loop_id"]]).encode()
    return base64.urlsafe_b64encode(raw).decode()


def _before(cursor: str | None) -> tuple[datetime, str] | None:
    if cursor is None:
        return None
    try:
        position = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
        if not isinstance(position, list) or len(position) != 2 or not all(isinstance(part, str) for part in position):
            raise ValueError
        timestamp, loop_id = position
        instant = datetime.fromisoformat(timestamp)
        if instant.tzinfo is None:
            raise ValueError
        return instant, str(UUID(loop_id))
    except ValueError:
        raise HTTPException(422, "Invalid Loop list cursor.") from None


async def _submit_first(
    store: Store, steps: LoopSteps | None, caller: Caller, loop: dict, experiment: dict,
) -> dict:
    first = experiment["runs"][0]
    if first["run_id"] is None and loop["status"] == "running":
        await _step(_execution(steps).submit_pending(caller.id, loop["loop_id"], experiment["number"], caller.credential))
        loop = await _load(store, loop["loop_id"], owner=caller.id)
        first = loop["experiments"][experiment["number"]]["runs"][0]
        if first["run_id"] is None and loop["status"] == "running":
            raise HTTPException(503, "Kitaru has not confirmed the first Run. Try again.")
    return loop


@router.post(
    "", status_code=201, response_model=models.LoopStarted,
    responses={200: {"model": models.LoopStarted, "description": "Start request replayed"}, **errors(403, 409)},
)
async def start_loop(
    body: models.StartLoop, response: Response, request: Request, caller: SignedIn, store: LoopStore, steps: Steps,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=255)],
):
    """Validate setup and start the Control Experiment. Repeat safely with the same key.

    Only a Bearer credential can start a Run. A dashboard session gets 403.
    """
    _require_bearer(caller)
    if not idempotency_key.strip() or not idempotency_key.isascii() or not idempotency_key.isprintable():
        raise HTTPException(422, "Idempotency-Key must be nonempty printable ASCII.")
    config = _setup(body)
    request_hash = _request_hash(config)
    result = await to_thread(store.find_start, caller.id, idempotency_key, request_hash)
    if result is None:
        try:
            prepared = await _step(_execution(steps).preflight(config, caller.account, caller.credential))
        except PreflightRejected as error:
            raise HTTPException(422, str(error)) from None
        config["n"] = prepared.preflight["n"]
        affordability = loop_rules.plan_submission(config, {}, {"accounted_cost_usd": "0"},
                                                   prepared.first_run.estimated_cost_usd)
        if "budget_stop" in affordability:
            raise HTTPException(422, affordability["budget_stop"])
        slug = re.sub(r"[^a-z0-9]+", "-", config["name"].lower()).strip("-")
        start = LoopStart(caller.id, config["name"], slug, prepared.agent_id, config, prepared.preflight,
                          idempotency_key, request_hash)
        result = await to_thread(store.start_loop, start, prepared.first_run)
    if result.disposition == "key_conflict":
        raise HTTPException(409, "This Idempotency-Key was already used with different Loop settings.")
    if result.disposition == "slug_conflict":
        raise HTTPException(409, f"Loop name {config['name']!r} is already in use for this agent.")
    assert result.loop_id is not None
    loop = await _load(store, result.loop_id, owner=caller.id)
    loop = await _submit_first(store, steps, caller, loop, loop["experiments"][0])
    if result.disposition == "replayed":
        response.status_code = 200
    elif loop["experiments"][0]["runs"][0]["run_id"] is None:
        raise HTTPException(422, loop["reason"] or "The Loop ended before the Control Run started.")
    return {
        **await _detail(store, loop, request),
        "worst_case": loop_rules.worst_case(loop["config"], loop_rules.dollars(loop["preflight"]["control_estimate_usd"])),
    }


@router.get("/baseline-preview", response_model=models.BaselineInspection, response_model_exclude_none=True)
async def preview_baseline(
    request: Request, caller: SignedIn, cohort_version_id: UUID, agent_version: models.Nonempty | None = None,
):
    """Suggest baseline selectors from the selected version's recorded cohort sessions before starting a Loop."""
    try:
        api = KitaruApi(request.app.state.kitaru, caller.credential)
        return await inspect_baseline(api, str(cohort_version_id), agent_version)
    except (PreflightRejected, loop_rules.ConfigError) as error:
        raise HTTPException(422, str(error)) from None
    except KitaruRejected as error:
        raise HTTPException(422, f"Kitaru refused a baseline preview read ({error.describe()}).") from None
    except KitaruTransient:
        raise HTTPException(503, "Kitaru could not finish the baseline preview. Try again.") from None


@router.get("", response_model=models.LoopList)
async def list_loops(
    caller: SignedIn, store: LoopStore, status: models.LoopStatus | None = None,
    owner_account_id: Annotated[str | None, Query(min_length=1, description="Filter by the Loop owner's Kitaru account ID.")] = None,
    agent_id: Annotated[str | None, Query(min_length=1, description="Filter by the Kitaru agent ID of the Loop.")] = None,
    cursor: Annotated[str | None, Query(max_length=512)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
):
    """List Loops across the deployment, newest first.

    The list reads the Loop store only. It makes no Kitaru call apart from the identity check, and
    it does not move a Loop.
    """
    rows = await to_thread(
        store.list_loops, owner_account_id, status=status, agent_id=agent_id, limit=limit + 1, before=_before(cursor),
    )
    return {
        "items": [_list_item(loop) for loop in rows[:limit]],
        "next_cursor": _cursor(rows[limit - 1]) if len(rows) > limit else None,
    }


@router.get("/{loop_id}", response_model=models.LoopDetail, responses=errors(404))
async def loop_status(loop_id: str, request: Request, caller: SignedIn, store: LoopStore, steps: Steps):
    """Read saved status. A call from the Loop owner also moves a running Loop.

    With a Bearer credential, the call can drive the Loop: it records a finished Run and starts the
    next Run. With a dashboard session, the call can only refresh the Loop: it records a finished Run
    and applies an end state, and it starts no Run. After a refresh, `next.action` can be
    `start_control`, `resume_start`, `replay` or `retry`: the Loop waits for a call that drives it.
    The wait limit applies to the two types of credential.
    """
    loop = await _load(store, loop_id)
    owned = loop["owner_account_id"] == caller.id
    moved = False
    if owned and loop["status"] == "running":
        decision = _choose(loop, now=datetime.now(timezone.utc))
        if steps is not None and decision["action"] == "stop_idle":
            await _step(steps.expire_waiting(caller.id, loop_id, caller.credential))
            loop = await _load(store, loop_id)
            moved = True
        elif steps is not None and decision["action"] not in ("needs_target", "needs_change"):
            move = steps.advance if can_drive(caller, loop) else steps.refresh
            await _step(move(caller.id, loop_id, caller.credential))
            loop = await _load(store, loop_id)
            moved = True
    if owned and steps is not None and not moved:
        # A drive or a refresh also does this. It changes nothing that the status shows.
        await _step(steps.delete_workers(caller.id, loop_id, caller.credential))
    return await _detail(store, loop, request)


@router.get(
    "/{loop_id}/experiments/{experiment}/runs/{run}", response_model=models.RunDetail, responses=errors(404),
)
async def run_evidence(loop_id: str, experiment: ExperimentNumber, run: RunNumber, caller: SignedIn, store: LoopStore):
    """Read the evidence collected for one Run."""
    item = await to_thread(store.get_run, None, loop_id, experiment, run)
    if item is None:
        raise HTTPException(404, "Run not found.")
    decided = loop_rules.decided_run(await _load(store, loop_id), experiment, item)
    return {**decided, "failed_cases": _failed_cases(decided)}


def _proposal(loop: dict, body: models.ProposeExperiment, override: dict, now: datetime) -> tuple[dict, RunPlan]:
    config = loop["config"]
    state = _baseline_state(loop)
    try:
        candidate = loop_rules.resolve_candidate(config, state, override, body.change, body.control_model)
    except loop_rules.CandidateError as error:
        raise HTTPException(422, str(error)) from None
    estimate = loop_rules.estimate_run(state, candidate["override"])
    if estimate is None and body.estimate_usd is None:
        raise HTTPException(422, "Provide an estimate for this proposed Experiment.")
    estimate = max(value for value in (estimate, body.estimate_usd) if value is not None)
    plan = RunPlan(estimate, config["cohort_version_id"], loop["preflight"]["agent_version_id"], now)
    return candidate, plan


def _existing_experiment(loop: dict, number: int, override: dict) -> dict | None:
    existing = next((item for item in loop["experiments"] if item["number"] == number), None)
    if existing and (existing.get("proposed_edit") or existing["override"]) != override:
        raise HTTPException(409, "This Experiment number already has a different change.")
    return existing


@router.post(
    "/{loop_id}/experiments", status_code=201, response_model=models.ExperimentAccepted,
    responses=errors(403, 404, 409),
)
async def propose_experiment(
    loop_id: str, body: models.ProposeExperiment, caller: SignedIn, store: LoopStore, steps: Steps,
):
    """Accept one proposed change and start the Experiment's first Run.

    Only a Bearer credential can start a Run. A dashboard session gets 403.
    """
    _require_bearer(caller)
    loop = await _load(store, loop_id, owner=caller.id)
    override = {key: value for key, value in (("model", body.model), ("system_prompt", body.system_prompt))
                if value is not None}
    existing = _existing_experiment(loop, body.experiment, override)
    if existing is None:
        now = datetime.now(timezone.utc)
        decision = _choose(loop, now=now)
        if loop["status"] == "running" and decision["action"] == "stop_idle":
            reason = await _step(_execution(steps).expire_waiting(caller.id, loop_id, caller.credential))
            if reason is not None:
                raise HTTPException(409, reason)
            loop = await _load(store, loop_id, owner=caller.id)
            decision = _choose(loop, now=now)
        if loop["status"] == "running" and (decision["action"], decision.get("experiment")) == ("needs_change", body.experiment):
            _execution(steps)
            # A proposal clears the wait. Serialize that write with expiry and task shutdown.
            lock = await to_thread(store.lock_loop, loop_id)
            if lock is None:
                raise HTTPException(503, "The Loop is busy. Try again.")
            try:
                loop = await _load(store, loop_id, owner=caller.id)
                now = datetime.now(timezone.utc)
                decision = _choose(loop, now=now)
                if (loop["status"] == "running"
                        and (decision["action"], decision.get("experiment")) == ("needs_change", body.experiment)):
                    candidate, plan = _proposal(loop, body, override, now)
                    await to_thread(
                        store.add_experiment, caller.id, loop_id, body.experiment, candidate["override"], candidate["change"], plan,
                        control_model=candidate["control_model"], base_experiment=candidate["base_experiment"],
                        proposed_edit=override, proposed_estimate_usd=body.estimate_usd,
                    )
            finally:
                await to_thread(lock.release)
            loop = await _load(store, loop_id, owner=caller.id)
            if loop["status"] == "running" and decision["action"] == "stop_idle":
                reason = await _step(_execution(steps).expire_waiting(caller.id, loop_id, caller.credential))
                if reason is not None:
                    raise HTTPException(409, reason)
                loop = await _load(store, loop_id, owner=caller.id)
        existing = _existing_experiment(loop, body.experiment, override)
        if existing is None:
            raise HTTPException(409, "The Loop is not waiting for this Experiment.")
    loop = await _submit_first(store, steps, caller, loop, existing)
    accepted = loop["experiments"][body.experiment]
    experiment_id = accepted["experiment_id"]
    if experiment_id is None:
        raise HTTPException(409, "This Experiment did not start because the Loop ended.")
    differing_fields = []
    if body.change.strip() != accepted["change"]:
        differing_fields.append("change")
    if body.estimate_usd != accepted.get("proposed_estimate_usd"):
        differing_fields.append("estimate_usd")
    notice = None
    if differing_fields:
        notice = {
            "differing_fields": differing_fields,
            "message": (
                f"Experiment {body.experiment} was already accepted. The original summary and estimate still apply. "
                "To try a different prompt/model pair, propose a new Experiment."
            ),
        }
    return {"experiment_id": experiment_id, "base_experiment": accepted.get("base_experiment"), "notice": notice}


@router.post("/{loop_id}/target", response_model=models.LoopDetail, responses=errors(404, 409))
async def set_target(loop_id: str, body: models.SetTarget, request: Request, caller: SignedIn, store: LoopStore,
                     steps: Steps):
    """Set the target of a Loop that waits for one after the Control Experiment.

    A Bearer credential and a dashboard session of the Loop owner can call it, because it starts no Run.
    The target must be higher than the mean of the Control Experiment, and it is fixed when it is set: a
    second call gets 409. The wait limit does not start again, so the Loop then waits for its first
    change until the same deadline.
    """
    await _load(store, loop_id, owner=caller.id)
    # Serialize the write with expiry and with a second call, as a proposal does. The wait limit is
    # checked under the lock, so a deadline that passes before the write ends the Loop and is never missed.
    lock = await to_thread(store.lock_loop, loop_id)
    if lock is None:
        raise HTTPException(503, "The Loop is busy. Try again.")
    expired = False
    try:
        loop = await _load(store, loop_id, owner=caller.id)
        action = _choose(loop, now=datetime.now(timezone.utc))["action"] if loop["status"] == "running" else None
        if action == "stop_idle":
            expired = True
        elif action != "needs_target":
            raise HTTPException(409, NOT_WAITING_FOR_TARGET)
        else:
            try:
                loop_rules.check_target(loop["config"], loop, body.target)
            except loop_rules.TargetError as error:
                raise HTTPException(422, str(error)) from None
            if not await to_thread(store.set_target, caller.id, loop_id, _decimal_string(body.target)):
                raise HTTPException(409, NOT_WAITING_FOR_TARGET)
    finally:
        await to_thread(lock.release)
    if expired:
        # Expiry takes the same lock, so it runs after the release.
        reason = await _step(_execution(steps).expire_waiting(caller.id, loop_id, caller.credential))
        raise HTTPException(409, reason or NOT_WAITING_FOR_TARGET)
    return await _detail(store, await _load(store, loop_id, owner=caller.id), request)


@router.post("/{loop_id}/cancel", response_model=models.LoopDetail, responses=errors(404))
async def cancel_loop(loop_id: str, request: Request, caller: SignedIn, store: LoopStore, steps: Steps):
    """Cancel a Loop that belongs to the caller. A terminal Loop stays terminal."""
    loop = await _load(store, loop_id, owner=caller.id)
    if loop["status"] == "running":
        await _step(_execution(steps).cancel(caller.id, loop_id, caller.credential))
        loop = await _load(store, loop_id, owner=caller.id)
        if loop["status"] == "running":
            raise HTTPException(503, "Kitaru has not confirmed cancellation. Try again.")
    return await _detail(store, loop, request)


@router.get("/{loop_id}/report", response_model=models.LoopReport, responses=errors(404, 409))
async def final_report(loop_id: str, caller: SignedIn, store: LoopStore):
    """Read the final outcome and winning change after a Loop ends."""
    loop = await _load(store, loop_id)
    if loop["status"] == "running":
        raise HTTPException(409, "The Loop is still running. Check its status.")
    return {**loop, **_totals(loop), **loop_rules.named_best_experiment(loop["config"], loop, loop["outcome"])}
