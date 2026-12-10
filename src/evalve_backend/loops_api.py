"""The v1 Loop routes. Reads are shared; only the Loop owner moves a Loop.

A Bearer credential of the Loop owner drives the Loop (starts a Run). A dashboard session of the
Loop owner refreshes it: it records a finished Run and applies an end state, and it starts no Run.
Only a Bearer credential of the Loop owner records the result of the Draft PR of a `passed` Loop.
"""

import base64
from bisect import bisect_left
from collections.abc import Awaitable, Callable
import json
import logging
import re
from asyncio import to_thread
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
from typing import Annotated, Literal, TypeVar
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException as StarletteHTTPException

from evalve_backend import loop_models as models, loop_rules
from evalve_backend.auth import Account, Credential, request_credential, require_account, verify_account
from evalve_backend.kitaru_api import KitaruApi, KitaruRejected, KitaruTransient
from evalve_backend.loop_steps import LoopSteps, PreflightRejected, StepUnavailable
from evalve_backend.preflight import inspect_baseline
from evalve_backend.store import REPLAY_CHUNK_CHARACTERS, LoopStart, ReplayKey, RunPlan, Store
from evalve_backend.task_failures import task_summary
from evalve_backend.task_sizing import TaskSize, choose_task_size, read_task_size, supports_fargate_size

logger = logging.getLogger(__name__)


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
            except StarletteHTTPException as error:
                if error.status_code != 400 or not isinstance(error.__cause__, UnicodeDecodeError):
                    raise
                # FastAPI gives a 400 of Starlette to a JSON body that is not UTF-8, before each dependency.
                # The body is not JSON, so the caller gets the same checks and the same 422 as for `json_invalid`.
                await self.check_caller(request, {"type": "json_invalid"})
                raise HTTPException(422, "Invalid or missing input at body.") from None
            response.headers["Cache-Control"] = "no-store"
            return response

        return route

    async def check_caller(self, request: Request, problem: dict) -> None:
        """Refuse a caller that has no good credential, before it gets a validation error."""
        if problem["type"] == "json_invalid":
            # FastAPI decodes JSON before calling dependencies. Check
            # identity here, too, before returning a validation error.
            account = await verify_account(request)
            if any(dependency.call is _reported_loop for dependency in self.dependant.dependencies):
                # The route of the Draft PR report refuses each other caller before it reads the body.
                caller = Caller(account, request_credential(request))
                await _reported_loop(request.path_params["loop_id"], caller, get_store(request))


def errors(*statuses: int) -> dict:
    responses = {status: {"model": models.ApiError} for status in statuses}
    # Keep the checked-in descriptions stable across Python HTTP status phrase changes.
    if 413 in responses:
        responses[413]["description"] = "Request Entity Too Large"
    if 422 in responses:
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
ONLY_OWNER_RECORDS_DRAFT_PR = (
    "Only a Bearer credential of the Loop owner can record the result of the draft PR. Use the Evalve MCP."
)


def can_drive(caller: Caller, loop: dict | None) -> bool:
    """True when this caller can start a Run of the Loop: a Bearer credential of the Loop owner.

    `loop` is None for the Loop that the call would start, which the caller would own. Loop routes
    use this check to decide whether the caller may drive a Loop.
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
EVIDENCE_PAGE_SIZE = 6
EVIDENCE_PAGE_BYTES = 24_000
STATUS_PROMPT_BYTES = 24_000


def _decimal_string(amount: Decimal) -> str:
    if amount.is_zero():
        return "0"
    sign, digits, exponent = amount.as_tuple()
    significant = tuple(map(int, "".join(map(str, digits)).rstrip("0")))
    return str(Decimal((sign, significant, exponent + len(digits) - len(significant))))


def _setup(body: models.StartLoop) -> dict:
    # Serialize only validated fields. Defaults and equivalent money values are
    # identical for retry purposes. Keep list order and preserve prompt text.
    cfg = body.model_dump(mode="json", exclude_none=True, exclude={"task_size"})
    cfg["budget_usd"] = _decimal_string(body.budget_usd)
    if body.control_estimate_usd is not None:
        cfg["control_estimate_usd"] = _decimal_string(body.control_estimate_usd)
    if body.judge_estimate_usd is not None:
        cfg["judge_estimate_usd"] = _decimal_string(body.judge_estimate_usd)
    if body.target is not None:
        cfg["target"] = _decimal_string(body.target)
    if body.improvement_over_control is not None:
        cfg["improvement_over_control"] = _decimal_string(body.improvement_over_control)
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
    # A start from before the field `draft_pr` has a hash with no `draft_pr`. The hash leaves out a false
    # value, so a repeat of that start with the same key is still the same request.
    config = {key: value for key, value in config.items() if key != "draft_pr" or value}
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


def _unknown_judges(loop: dict) -> list[str]:
    """The Judges whose cost is not included in the spend: each one a collected Run could not price, and each one Preflight could not price
    that no collected Run has evaluated yet. A Judge that Preflight could not price may be priced later, after
    the price catalog is refreshed. A Run that is missing, or stored before `judge_evaluated`, evaluated none."""
    results = [run["result"] for experiment in loop["experiments"] for run in experiment["runs"] if run["result"]]
    unknown = {ref for result in results for ref in result.get("judge_cost_unknown", [])}
    evaluated = {ref for result in results for ref in result.get("judge_evaluated", [])}
    unpriced = {ref for ref in loop["preflight"].get("judge_cost_unknown", []) if ref not in evaluated}
    return sorted(unknown | unpriced)


def _totals(loop: dict) -> dict:
    recorded, accounted = loop_rules.accounted_spend(loop)
    results = [run["result"] for experiment in loop["experiments"] for run in experiment["runs"] if run["result"]]
    repriced = sum((loop_rules.dollars(result.get("repriced_cost_usd", "0")) for result in results), Decimal(0))
    judge_estimate = sum((loop_rules.dollars(result.get("judge_estimate_usd", "0")) for result in results), Decimal(0))
    judge_recorded = sum((loop_rules.dollars(result.get("judge_recorded_usd", "0")) for result in results), Decimal(0))
    judge_unknown = sorted({ref for result in results for ref in result.get("judge_cost_unknown", [])})
    return {
        "spend": {"recorded_usd": recorded, "accounted_usd": accounted, "repriced_usd": repriced,
                  "judge_recorded_usd": judge_recorded, "judge_estimate_usd": judge_estimate,
                  "judge_cost_unknown": judge_unknown,
                  "budget_usd": loop["config"]["budget_usd"]},
        "runs": {"used": sum(len(e["runs"]) for e in loop["experiments"]),
                 "max": loop_rules.complete_run_limit(loop["config"])},
        "winner": _winner(loop),
    }


def _failed_positions(rows: list[dict]) -> list[int]:
    return [index for index, row in enumerate(rows) if row["passed"] is False]


def _json_bytes(value) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str).encode())


def _page_evidence(
    rows: list[dict], positions: list[int] | range, offset: int, page_size: int, *, chunk_oversized: bool,
) -> tuple[list[dict], dict, str | None]:
    # Positions in the stored evidence stay fixed when a later Control Run removes an earlier failure.
    start = bisect_left(positions, offset)
    page = []
    oversized = None
    remaining_bytes = EVIDENCE_PAGE_BYTES
    for position in positions[start:start + page_size]:
        row = rows[position]
        size = _json_bytes(row) + 1
        if size > remaining_bytes:
            if not page and chunk_oversized:
                oversized = row["replay_id"]
            break
        remaining_bytes -= size
        page.append(row)
    next_index = start + len(page) + int(oversized is not None)
    remaining = len(positions) - next_index
    return page, {"total": len(positions), "remaining": remaining,
                  "next_offset": positions[next_index] if remaining else None}, oversized


async def _proposal_evidence(store: Store, loop: dict) -> dict | None:
    selection = loop_rules.proposal_evidence_run(loop)
    if selection is None:
        return None
    experiment, number = selection
    saved = await to_thread(store.get_run, None, loop["loop_id"], experiment, number)
    decided = loop_rules.decided_run(loop, experiment, saved)
    rows = decided.get("evidence") or []
    failures, page, _ = _page_evidence(
        rows, _failed_positions(rows), 0, EVIDENCE_PAGE_SIZE, chunk_oversized=False,
    )
    return {
        "experiment_number": experiment, "run_number": number, "run_id": decided["run_id"],
        "sessions": decided["result"]["sessions"], "failed_cases": failures, "evidence_page": page,
    }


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
    eligible_bases = [
        {"experiment_number": number, **loop_rules.experiment_prompt_model(state, number, state["control_model"])}
        for number in loop_rules.eligible_bases(config, loop)
    ]
    return {
        "eligible_bases": eligible_bases,
        "latest_run": await _proposal_evidence(store, loop),
        "base_experiment": base, **loop_rules.experiment_prompt_model(state, base, state["control_model"]),
        "mean": loop_rules.actual_mean_text(scores["mean"]) if scores["mean"] is not None else None,
        "sessions": [{"session_id": session, **score} for session, score in scores["sessions"].items()],
        "failed_cases": [_sample_preview(evidence[failed_by_session[session][0]][session])
                         | {"failed_runs": len(failed_by_session[session]), "scored_runs": len(first)}
                         for session in failed],
        "passing_cases": [_sample_preview(evidence[passed_by_session[session]][session]) for session in passing],
    }


async def _worker_warnings(request: Request, caller: Caller, loop: dict) -> list[str]:
    """sc-578: the live workers outside the Loop that can take its tasks, read with the caller's credential.

    Advisory only: the Loop continues, and Kitaru can still give a task to such a worker. Only the executor
    `fargate` warns: there each worker of a Loop has a job scope. With the executor `kitaru`, the workers
    that run a Loop have no job scope, so a warning would name them. A Loop that has ended has no task to
    take. If Kitaru cannot give the worker list, the reply has no warning.
    """
    if request.app.state.executor != "fargate" or loop["status"] != "running":
        return []
    try:
        workers = await KitaruApi(request.app.state.kitaru, caller.credential).list_workers()
        return loop_rules.worker_warnings(workers, loop["preflight"]["agent_version_id"])
    except (KitaruTransient, KitaruRejected, KeyError, TypeError, AttributeError) as error:
        logger.warning("The worker list could not be read for a Loop reply (%s).", type(error).__name__)
        return []


def _compact_prompts(needs: dict) -> None:
    """Keep one copy of each exact prompt, with the recommended base first in the byte allowance."""
    shown = {}
    remaining = STATUS_PROMPT_BYTES
    for entry in (needs, *needs["eligible_bases"]):
        prompt = entry["system_prompt"]
        if prompt is None:
            continue
        if prompt in shown:
            entry.update(system_prompt=None, system_prompt_omitted=True, system_prompt_from_experiment=shown[prompt])
            continue
        size = _json_bytes(prompt)
        if size > remaining:
            entry.update(system_prompt=None, system_prompt_omitted=True)
        else:
            shown[prompt] = entry.get("experiment_number", needs["base_experiment"])
            remaining -= size
    needs["overrides_tried"] = [
        _model_only(edit) | {"system_prompt_omitted": True} if "system_prompt" in edit else edit
        for edit in needs["overrides_tried"]
    ]


def _model_only(override: dict) -> dict:
    return {key: value for key, value in override.items() if key != "system_prompt"}


async def _detail(
    store: Store, loop: dict, request: Request, *, benchmark: bool = False, compact: bool = False,
) -> dict:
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
    settings = request.app.state.settings
    summary = None
    tasks = []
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
    config = loop["config"]
    setup = config | {"effective_target": loop_rules.effective_target(config, loop)}
    checked = loop["preflight"]
    if checked.get("control_prompt") and checked.get("control_model"):
        setup = setup | {"control_prompt": checked["control_prompt"], "control_model": checked["control_model"]}
    best = loop_rules.named_best_experiment(loop["config"], loop, loop["outcome"])
    if compact:
        # Draft PR instructions use the exact Control and winning prompts, plus the kinds of edit in the history.
        if loop["outcome"] != "passed" or not config.get("draft_pr"):
            setup = {key: value for key, value in setup.items() if key != "control_prompt"}
        for experiment in experiments:
            experiment["system_prompt_omitted"] = "system_prompt" in experiment["override"]
            experiment["override"] = _model_only(experiment["override"])
            if (edit := experiment.get("proposed_edit")) is not None:
                experiment["proposed_system_prompt_omitted"] = "system_prompt" in edit
                experiment["proposed_edit"] = _model_only(edit)
        if (best_experiment := best["best_experiment"]) is not None:
            best_experiment["system_prompt_omitted"] = "system_prompt" in best_experiment["override"]
            best_experiment["override"] = _model_only(best_experiment["override"])
        if needs is not None:
            _compact_prompts(needs)
    totals = _totals(loop)
    unknown_judges = _unknown_judges(loop)
    return {**loop, **totals, **best, "experiments": experiments, "setup": setup, "next": decision,
            "warnings": loop_rules.judge_cost_warnings(unknown_judges),
            "needs": needs, "loop_task": summary, "task_size": asdict(read_task_size(loop, settings.fargate)),
            "benchmark_task_attempts": [
                {key: task.get(key) for key in ("attempt", "task_arn", "state", "created_at", "first_poll_at")}
                for task in tasks
            ] if benchmark else None,
            # A Loop that was stored before these fields has neither.
            "source_commit": checked.get("source_commit"), "agent_name": checked.get("agent_name")}


def _list_item(loop: dict) -> dict:
    """One row of the Loop list, from the same rules as the status call, so the two agree."""
    totals = _totals(loop)
    control_mean, _ = loop_rules.control_mean(loop["config"], loop)
    winner = totals["winner"]
    return {
        **loop, "hypothesis": loop["config"].get("hypothesis"), "experiments": len(loop["experiments"]),
        "control_mean": loop_rules.actual_mean_text(control_mean) if control_mean is not None else None,
        "winner_mean": winner["mean"] if winner is not None else None,
        "spend": totals["spend"],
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
    settings = request.app.state.settings
    override = body.task_size
    hash_input = config if override is None else config | {"task_size": override.model_dump()}
    request_hash = _request_hash(hash_input)
    legacy_request_hash = None
    if body.target is None:
        if body.improvement_over_control is None:
            legacy_request_hash = _request_hash(hash_input | {"improvement_over_control": "0.5"})
        elif config["improvement_over_control"] == "0.5":
            # Legacy starts hashed explicit and implicit 0.5 identically. Distinguish new
            # explicit 0.5 starts so a retry omitting the rule conflicts with those keys.
            legacy_request_hash = request_hash
            request_hash = _request_hash(hash_input | {"explicit_legacy_target_share": True})
    result = await to_thread(store.find_start, caller.id, idempotency_key, request_hash, legacy_request_hash)
    if result is None:
        if override is not None:
            if not settings.allow_task_size_override:
                raise HTTPException(403, "Task size overrides require EVALVE_ALLOW_TASK_SIZE_OVERRIDE=1.")
            if request.app.state.executor != "fargate" or settings.fargate is None:
                raise HTTPException(422, "Task size overrides require the Fargate executor.")
            if not supports_fargate_size(override.cpu, override.memory):
                raise HTTPException(422, "The requested task_size CPU and memory are not a supported Fargate pair.")
        try:
            prepared = await _step(_execution(steps).preflight(config, caller.account, caller.credential))
        except PreflightRejected as error:
            raise HTTPException(422, str(error)) from None
        config["n"] = prepared.preflight["n"]
        config["k"] = prepared.preflight["k"]
        affordability = loop_rules.plan_submission(config, {}, {"accounted_cost_usd": "0"},
                                                   prepared.first_run.estimated_cost_usd)
        if "budget_stop" in affordability:
            raise HTTPException(422, affordability["budget_stop"])
        slug = re.sub(r"[^a-z0-9]+", "-", config["name"].lower()).strip("-")
        task_size = (
            choose_task_size(
                prepared.preflight["cohort_size"],
                settings.fargate if request.app.state.executor == "fargate" else None,
            )
            if override is None
            else TaskSize(override.cpu, override.memory, override.max_replays, "override")
        )
        start = LoopStart(caller.id, config["name"], slug, prepared.agent_id, config, prepared.preflight,
                          idempotency_key, request_hash, task_size=task_size, legacy_request_hash=legacy_request_hash)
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
    detail = await _detail(store, loop, request)
    return {
        **detail,
        "warnings": detail["warnings"] + await _worker_warnings(request, caller, loop),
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


@router.get("/{loop_id}", response_model=models.LoopDetail, responses=errors(403, 404))
async def loop_status(
    loop_id: str, request: Request, caller: SignedIn, store: LoopStore, steps: Steps,
    benchmark: Literal["single_run", "full_loop", "observe"] | None = None,
    compact: bool = False,
):
    """Read saved status. A call from the Loop owner also moves a running Loop.

    With a Bearer credential, the call can drive the Loop: it records a finished Run and starts the
    next Run. With a dashboard session, the call can only refresh the Loop: it records a finished Run
    and applies an end state, and it starts no Run. After a refresh, `next.action` can be
    `start_control`, `resume_start`, `replay` or `retry`: the Loop waits for a call that drives it.
    The wait limit applies to the two types of credential. Compact status limits prompt text
    for active Loops. Read an individual Experiment's exact prompt from its prompt route.
    Benchmark modes require the owner's Bearer credential and EVALVE_ALLOW_TASK_SIZE_OVERRIDE=1.
    Both driving modes include Loop task attempts. Single-Run mode will recover the current Run
    and collect it but will not start the next Run. Observe mode only reads stored state.
    """
    loop = await _load(store, loop_id)
    if benchmark is not None:
        if not request.app.state.settings.allow_task_size_override or not can_drive(caller, loop):
            raise HTTPException(403, "Benchmark status requires the Loop owner's Bearer credential and task size overrides.")
        if benchmark == "observe":
            return await _detail(store, loop, request, benchmark=True, compact=compact)
    owned = loop["owner_account_id"] == caller.id
    moved = False
    if owned and loop["status"] == "running":
        decision = _choose(loop, now=datetime.now(timezone.utc))
        if steps is not None and decision["action"] == "stop_idle":
            await _step(steps.expire_waiting(caller.id, loop_id, caller.credential))
            loop = await _load(store, loop_id)
            moved = True
        elif steps is not None and decision["action"] != "needs_change":
            if benchmark == "single_run":
                await _step(steps.advance(caller.id, loop_id, caller.credential, start_next=False))
            else:
                move = steps.advance if can_drive(caller, loop) else steps.refresh
                await _step(move(caller.id, loop_id, caller.credential))
            loop = await _load(store, loop_id)
            moved = True
    if owned and steps is not None and not moved:
        # A drive or a refresh also does this. It changes nothing that the status shows.
        await _step(steps.delete_workers(caller.id, loop_id, caller.credential))
    detail = await _detail(store, loop, request, benchmark=benchmark is not None, compact=compact)
    detail["warnings"] += await _worker_warnings(request, caller, loop)
    return detail


@router.get(
    "/{loop_id}/experiments/{experiment}/prompt", response_model=models.ProposalBase, responses=errors(404),
)
async def experiment_prompt(loop_id: str, experiment: ExperimentNumber, caller: SignedIn, store: LoopStore):
    """Read the exact system prompt and model of an Experiment."""
    loop = await _load(store, loop_id)
    if experiment >= len(loop["experiments"]):
        raise HTTPException(404, "Experiment not found.")
    state = _baseline_state(loop)
    return {"experiment_number": experiment, **loop_rules.experiment_prompt_model(state, experiment, state["control_model"])}


@router.get(
    "/{loop_id}/experiments/{experiment}/runs/{run}", response_model=models.RunDetail, responses=errors(404),
)
async def run_evidence(
    loop_id: str, experiment: ExperimentNumber, run: RunNumber, caller: SignedIn, store: LoopStore,
    offset: Annotated[int | None, Query(ge=0)] = None,
    page_size: Annotated[int | None, Query(ge=1, le=50)] = None,
    replays: Literal["all", "failed"] = "all",
):
    """Read original Replay evidence. A page can include all Replays or only failures."""
    item = await to_thread(store.get_run, None, loop_id, experiment, run)
    if item is None:
        raise HTTPException(404, "Run not found.")
    decided = loop_rules.decided_run(await _load(store, loop_id), experiment, item)
    rows = decided.get("evidence") or []
    failures = _failed_positions(rows)
    if offset is None and page_size is None and replays == "all":
        return {**decided, "failed_count": len(failures), "failed_cases": [rows[index] for index in failures]}
    positions = failures if replays == "failed" else range(len(rows))
    page, pagination, oversized_replay_id = _page_evidence(
        rows, positions, offset or 0, page_size or EVIDENCE_PAGE_SIZE, chunk_oversized=True,
    )
    return {**decided, "evidence": page, "failed_count": len(failures),
            "failed_cases": [],
            "evidence_page": pagination, "oversized_replay_id": oversized_replay_id}


@router.get(
    "/{loop_id}/experiments/{experiment}/runs/{run}/replays/{replay_id}/chunk",
    response_model=models.ReplayChunk, responses=errors(404, 409),
)
async def replay_chunk(
    loop_id: str, experiment: ExperimentNumber, run: RunNumber, replay_id: str, caller: SignedIn, store: LoopStore,
    offset: Annotated[int, Query(ge=0)] = 0,
    revision: Annotated[str | None, Query(pattern=r"^[0-9a-f]{64}$")] = None,
):
    """Read one chunk of a Replay as JSON text, with offsets measured in characters."""
    key = ReplayKey(loop_id, experiment, run, replay_id)
    chunk = await to_thread(store.get_replay_chunk, key, offset)
    if chunk is None:
        chunk = await _prepare_replay_chunk(store, key, offset)
    if offset and revision != chunk["revision"]:
        raise HTTPException(409, "The Replay revision changed or was omitted. Start at offset 0.")
    end = offset + REPLAY_CHUNK_CHARACTERS
    return {**chunk, "replay_id": replay_id, "offset": offset,
            "next_offset": end if end < chunk["total_characters"] else None}


async def _prepare_replay_chunk(store: Store, key: ReplayKey, offset: int) -> dict:
    item = await to_thread(store.get_run, None, key.loop_id, key.experiment, key.run)
    if item is None:
        raise HTTPException(404, "Run not found.")
    row = next((entry for entry in item.get("evidence") or [] if entry["replay_id"] == key.replay_id), None)
    if row is None:
        raise HTTPException(404, "Replay not found in this Run.")
    loop = await _load(store, key.loop_id)
    decided = loop_rules.decided_run(loop, key.experiment, item | {"evidence": [row]})
    data = models.ReplayEvidence.model_validate(decided["evidence"][0]).model_dump(mode="json")
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    revision = sha256(text.encode()).hexdigest()
    if len(text) > REPLAY_CHUNK_CHARACTERS:
        control_runs = loop["experiments"][0]["runs"]
        control_run = max((run["number"] for run in control_runs if run["collected_at"] is not None), default=0)
        await to_thread(store.save_replay_chunks, key, control_run, revision, text)
    return {"revision": revision, "total_characters": len(text), "text": text[offset:offset + REPLAY_CHUNK_CHARACTERS]}


def _proposal(loop: dict, body: models.ProposeExperiment, override: dict, now: datetime) -> tuple[dict, RunPlan]:
    config = loop["config"]
    state = _baseline_state(loop)
    try:
        candidate = loop_rules.resolve_candidate(
            config, state, override, body.change, body.control_model, base_experiment=body.base_experiment,
        )
    except loop_rules.CandidateError as error:
        raise HTTPException(422, str(error)) from None
    estimate = loop_rules.estimate_run(state, candidate["override"])
    if estimate is None and body.estimate_usd is None:
        raise HTTPException(422, "Provide an estimate for this proposed Experiment.")
    estimate = max(value for value in (estimate, body.estimate_usd) if value is not None)
    plan = RunPlan(estimate, config["cohort_version_id"], loop["preflight"]["agent_version_id"], now)
    return candidate, plan


def _existing_experiment(loop: dict, body: models.ProposeExperiment, override: dict) -> dict | None:
    existing = next((item for item in loop["experiments"] if item["number"] == body.experiment), None)
    if existing is None:
        return None
    if (existing.get("proposed_edit") or existing["override"]) != override:
        raise HTTPException(409, "This Experiment number already has a different change.")
    base = body.base_experiment
    if base is None and existing.get("base_rationale") is not None:
        # Each earlier Experiment was finished before this proposal. Later scores cannot change its default.
        earlier = loop | {"experiments": loop["experiments"][:body.experiment]}
        base = loop_rules.experiment_base(loop["config"], earlier)
    if base is not None and base != existing.get("base_experiment"):
        raise HTTPException(409, "This Experiment number already has a different base selection.")
    return existing


@router.post(
    "/{loop_id}/experiments", status_code=201, response_model=models.ExperimentAccepted,
    responses=errors(403, 404, 409),
)
async def propose_experiment(
    loop_id: str, body: models.ProposeExperiment, request: Request, caller: SignedIn, store: LoopStore, steps: Steps,
):
    """Accept one proposed change and start the Experiment's first Run.

    Only a Bearer credential can start a Run. A dashboard session gets 403.
    """
    _require_bearer(caller)
    loop = await _load(store, loop_id, owner=caller.id)
    override = {key: value for key, value in (("model", body.model), ("system_prompt", body.system_prompt))
                if value is not None}
    if (body.base_experiment is None) != (body.base_rationale is None):
        raise HTTPException(422, "Provide the base Experiment and its rationale together.")
    existing = _existing_experiment(loop, body, override)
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
                        proposed_edit=override, proposed_estimate_usd=body.estimate_usd, base_rationale=body.base_rationale,
                    )
            finally:
                await to_thread(lock.release)
            loop = await _load(store, loop_id, owner=caller.id)
            if loop["status"] == "running" and decision["action"] == "stop_idle":
                reason = await _step(_execution(steps).expire_waiting(caller.id, loop_id, caller.credential))
                if reason is not None:
                    raise HTTPException(409, reason)
                loop = await _load(store, loop_id, owner=caller.id)
        existing = _existing_experiment(loop, body, override)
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
    if body.base_rationale is not None and body.base_rationale != accepted.get("base_rationale"):
        differing_fields.append("base_rationale")
    notice = None
    if differing_fields:
        notice = {
            "differing_fields": differing_fields,
            "message": (
                f"Experiment {body.experiment} was already accepted. The original proposal details still apply. "
                "To try a different prompt/model pair, propose a new Experiment."
            ),
        }
    return {
        "experiment_id": experiment_id, "base_experiment": accepted.get("base_experiment"),
        "base_rationale": accepted.get("base_rationale"), "notice": notice,
        "warnings": await _worker_warnings(request, caller, loop),
    }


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


async def _reported_loop(loop_id: str, caller: SignedIn, store: LoopStore) -> dict:
    """Load the Loop of a Draft PR report and refuse each caller that cannot report.

    This is a dependency, because FastAPI resolves a dependency before it checks the body. Thus a
    different caller gets 403 also when its body has a wrong form. `LoopRoute.check_caller` calls it for a
    body that is not JSON, which FastAPI refuses before each dependency.
    """
    loop = await _load(store, loop_id)
    # The coding agent that drives the Loop makes the draft PR, so the rule for the caller is the same.
    if not can_drive(caller, loop):
        raise HTTPException(403, ONLY_OWNER_RECORDS_DRAFT_PR)
    return loop


ReportedLoop = Annotated[dict, Depends(_reported_loop)]


@router.put("/{loop_id}/draft-pr", response_model=models.LoopDetail, responses=errors(403, 404, 409))
async def record_draft_pr(
    loop: ReportedLoop, body: models.DraftPrReport, request: Request, caller: SignedIn, store: LoopStore,
):
    """Record the result of the Draft PR of a `passed` Loop that asked for one. Repeat safely with the same body.

    The coding agent of the Loop owner makes the draft PR and reports it here. The backend checks only the
    form of the report and makes no call to GitHub. Only a Bearer credential of the Loop owner can report.
    A record with the state `opened` or `not_created` is final. A record with the state `failed` can be
    replaced. The Loop stays `passed`. A field that is null is the same as a field
    that the body does not have.
    """
    loop_id = loop["loop_id"]
    record = body.model_dump(exclude_none=True)
    problem = loop_rules.draft_pr_report_problem(loop_id, record)
    if problem is not None:
        raise HTTPException(422, problem)
    refusal = loop_rules.draft_pr_refusal(loop, record)
    if refusal is None and not await to_thread(store.record_draft_pr, caller.id, loop_id, record):
        # A different call stored a final record between the read and the write.
        loop = await _load(store, loop_id)
        refusal = loop_rules.draft_pr_refusal(loop, record) or loop_rules.DRAFT_PR_NOT_STORED
    if refusal is not None:
        raise HTTPException(409, refusal)
    return await _detail(store, await _load(store, loop_id), request)


@router.get("/{loop_id}/report", response_model=models.LoopReport, responses=errors(404, 409))
async def final_report(loop_id: str, caller: SignedIn, store: LoopStore):
    """Read the final outcome and winning change after a Loop ends."""
    loop = await _load(store, loop_id)
    if loop["status"] == "running":
        raise HTTPException(409, "The Loop is still running. Check its status.")
    return {**loop, **_totals(loop), **loop_rules.named_best_experiment(loop["config"], loop, loop["outcome"])}
