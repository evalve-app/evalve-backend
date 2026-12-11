"""Request and response schemas for the v1 Loop API."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictBool, StrictInt, StringConstraints, field_validator

from typing_extensions import TypedDict

from evalve_backend.task_sizing import TaskSizeReason

LoopStatus = Literal["running", "completed", "failed", "cancelled"]
LoopOutcome = Literal["passed", "already_passing", "max_experiments", "budget_reached", "stopped_idle", "stopped_by_user", "error"]
NextAction = Literal["start_control", "resume_start", "collect", "replay", "retry", "needs_change",
                     "stop_success", "stop_attempt_cap", "stop_budget", "stop_idle", "stop_incomplete",
                     "stop_no_evaluator"]
ChangeType = Literal["system_prompt", "model"]
SessionGroup = Literal["consistent_pass", "inconsistent", "consistent_fail"]
SessionResult = Literal["pass", "fail", "not_counted", "unscored"]
RunOutcome = Literal["complete", "incomplete"]
ExperimentState = Literal["running", "complete", "incomplete", "confirming", "passed", "not_passed"]
Nonempty = Annotated[str, Field(min_length=1)]
Money = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]
PositiveCount = Annotated[StrictInt, Field(ge=1)]
Target = Annotated[Decimal, Field(ge=0, le=1, allow_inf_nan=False)]
Rigor = Literal["low", "medium", "high"]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Evaluator(Input):
    ref: Nonempty
    params: dict[str, JsonValue] = Field(default_factory=dict)
    connection_id: Nonempty | None = None


class ReplayPolicy(BaseModel):
    model_config = ConfigDict(extra="allow")

    type: Nonempty
    scope: str | None = None
    on_miss: Nonempty | None = None


class ToolPolicy(Input):
    default: ReplayPolicy
    tools: dict[str, ReplayPolicy] = Field(default_factory=dict)


class LoopSettings(Input):
    name: Nonempty
    cohort_version_id: Nonempty
    evaluators: list[Evaluator]
    judge_models: dict[str, Nonempty] | None = Field(default=None, description=(
        "Judge model IDs keyed by selected evaluator reference. The coding agent fills these in from the evaluator configs."
    ))
    judge_estimate_usd: Money | None = Field(
        default=None, description=(
            "Fixed cost in USD per evaluation for a Judge whose model is unknown or has no price in the catalog."
        ),
    )
    tool_policy: ToolPolicy
    allowed_changes: list[ChangeType]
    allowed_models: list[Nonempty]
    max_experiments: PositiveCount = Field(description="The limit on changed Experiments. The Control Experiment does not count.")
    budget_usd: Money
    rigor: Rigor = Field(default="medium", description="Default Run counts for the cohort size.")
    n: PositiveCount | None = Field(
        default=None, description="Overrides the Rigor default for Runs per set. Confirmation is a second set of n Runs.",
    )
    k: PositiveCount | None = Field(
        default=None, description="Overrides the Rigor default for the k of mean pass^k. Must not exceed n.",
    )
    target: Target | None = Field(
        default=None, description="Absolute Target. Overrides the rule. Refused together with improvement_over_control.",
    )
    improvement_over_control: Target | None = Field(default=None, gt=0, description=(
        "Share of the Control Experiment's shortfall from a mean pass^k of 1.0 that the Target asks "
        "an Experiment to remove. 0.75 when neither this nor target is given."
    ))
    agent_version: Nonempty | None = None
    control_model: Nonempty | None = Field(
        default=None, description="Optional requested-model selector. Verified against recorded Control Replay calls.",
    )
    control_prompt: str | None = Field(
        default=None, description="Optional system prompt selector. Verified against recorded Control Replay calls.",
    )
    control_estimate_usd: Money | None = None
    hypothesis: str | None = None
    allow_live_tools: StrictBool = False
    draft_pr: StrictBool = Field(default=False, description=(
        "True when the Teammate asks for a draft PR at the end of a `passed` Loop. The start is then refused "
        "when the pinned agent version records no commit."
    ))


class TaskSizeInput(Input):
    cpu: PositiveCount = Field(description="Task CPU in ECS CPU units (1024 per vCPU).")
    memory: PositiveCount = Field(description="Task memory in MiB.")
    max_replays: PositiveCount = Field(description="Maximum concurrent Replays on the Loop task.")


class LoopTaskSize(TaskSizeInput):
    reason: TaskSizeReason


class StartLoop(LoopSettings):
    task_size: TaskSizeInput | None = Field(
        default=None, description="Operator override. Requires EVALVE_ALLOW_TASK_SIZE_OVERRIDE=1.",
    )


class ProposeExperiment(Input):
    experiment: Annotated[StrictInt, Field(ge=1)]
    base_experiment: Annotated[StrictInt, Field(ge=0)] | None = None
    base_rationale: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)] | None = None
    change: Nonempty
    system_prompt: Nonempty | None = None
    model: Nonempty | None = None
    estimate_usd: Money | None = None
    control_model: Nonempty | None = None


class BaselineSelectors(BaseModel):
    control_prompt: str | None = None
    control_model: str | None = None


class BaselineCandidate(BaseModel):
    system_prompt: str
    requested_model: str
    components: list[str]
    selectors: BaselineSelectors


class BaselineInspection(BaseModel):
    agent_version: str
    cohort_size: int
    sessions_with_pairs: int
    candidates: list[BaselineCandidate]


class ApiError(BaseModel):
    detail: str


class LoopSummary(BaseModel):
    loop_id: str
    name: str
    slug: str
    agent_id: str
    owner_account_id: str
    status: LoopStatus
    outcome: LoopOutcome | None
    reason: str | None
    created_at: datetime
    updated_at: datetime


class RunEvaluation(BaseModel):
    """The verdict of one evaluator for one session in one Run."""

    passed: bool | None = Field(description="The verdict. Null for an N/A and for a missing result.")
    n_a: bool = Field(description="True when the evaluator wrote results and none has a verdict.")
    counts: bool = Field(description=(
        "False when the evaluator does not apply to the session: a Run of the Control Experiment gave an N/A for "
        "it. In a Run of the Control Experiment an N/A in that Run also does not count. Where the evaluator "
        "applies, an N/A after the Control Experiment is a fail."
    ))


class RunSession(BaseModel):
    """The result of one session in one Run, by the same rules as the passes, the groups and the mean."""

    session_id: str
    result: SessionResult = Field(description=(
        "`pass` when each evaluation that counts is a pass, else `fail`. `not_counted` when no evaluation counts. "
        "`unscored` when the Run could not score the session."
    ))
    cost_usd: Decimal | None = Field(description="The reported cost of the session in the Run, including recovered costs. "
                                                 "Null when none of the session's Replays has a full cost.")
    evaluations: dict[str, RunEvaluation] = Field(description="Each evaluator by its `name@version`.")


class ProvisionalSession(BaseModel):
    """The Provisional result of one session in the open Run (ADR 0014). It can change when the Run is
    collected, and it decides nothing."""

    session_id: str
    result: SessionResult = Field(description=(
        "By the rules of a collected Run: `pass` when each evaluation that counts is a pass, else `fail`. "
        "`not_counted` when no evaluation counts."
    ))
    evaluations: dict[str, RunEvaluation] = Field(description="Each evaluator by its `name@version`.")


class RunResult(BaseModel):
    run_id: str
    run_status: str
    run_error: str | None = None
    # The tasks of the Run that a worker outside the Loop ran. Only a Run that failed the `worker_id` check has it.
    foreign_tasks: int | None = None
    claimed_agent_tasks: Annotated[StrictInt, Field(ge=0)] | None = Field(
        default=None, description="Agent tasks ever claimed, including requeued tasks. Null when history is unknown or absent.",
    )
    outcome: RunOutcome = Field(description=(
        "A Run has no colour. A `complete` Run reports `passed` of `passed` + `failed` sessions passed; a session "
        "to which no evaluator applies is in neither count. An `incomplete` Run decides nothing and gets a retry."
    ))
    passed: int = Field(description="The sessions in `sessions` with the result `pass`.")
    failed: int = Field(description="The sessions in `sessions` with the result `fail`.")
    unscored: int
    missing_session_ids: list[str]
    kitaru_cost_usd: Decimal = Field(description="Known model-call costs supplied by Kitaru.")
    repriced_cost_usd: Decimal = Field(description="Model-call costs calculated by the backend from recorded usage.")
    judge_estimate_usd: Decimal = Field(default=Decimal(0), description="Estimated Judge cost for this Run.")
    judge_recorded_usd: Decimal = Field(default=Decimal(0), description="Judge cost priced from reported usage for this Run.")
    judge_cost_unknown: list[str] = Field(default_factory=list, description="Evaluator references with unknown Judge cost.")
    recorded_cost_usd: Decimal
    cost_usd: Decimal = Field(description="Run cost before any budget adjustment for incomplete cost or scoring.")
    cost_incomplete: bool
    sessions: list[RunSession] = Field(description="Each session of the cohort, in cohort order.")


class RunSummary(BaseModel):
    number: int
    run_id: str | None
    cohort_version_id: str
    agent_version_id: str
    estimated_cost_usd: Decimal
    submit_started_at: datetime
    collected_at: datetime | None
    result: RunResult | None
    provisional: list[ProvisionalSession] | None = Field(description=(
        "The Provisional results of the open Run, in cohort order: one entry for each session that the collect "
        "of the Run would score with what Kitaru has now. They are not final and decide nothing. A status call "
        "of the Loop owner reads them again; each other call gets the stored value. Null for a Run with a "
        "result, for an open Run before the first read, and for each Run of an ended Loop."
    ))


class EvaluationEvidence(BaseModel):
    """The evaluation of one evaluator for one session: each result that the evaluator wrote, combined."""

    id: str | None
    passed: bool | None = Field(description="The verdict: true when each result with a verdict passes. Null for an N/A "
                                            "and for a missing result.")
    explanation: str | None
    n_a: bool = Field(default=False, description="True when the evaluator wrote results and none has a verdict.")
    counts: bool = Field(default=True, description=(
        "False when the evaluator does not apply to the session: a Run of the Control Experiment gave an N/A "
        "for it. The result then does not count. Where the evaluator applies, an N/A after the Control "
        "Experiment is a fail."
    ))


class CaseEvidence(BaseModel):
    case: str
    baseline_session_id: str
    replay_id: str
    replay_status: str
    result_session_id: str | None
    result_status: str | None
    error: str | None
    passed: bool | None
    counts: bool = Field(default=True, description=(
        "False when no evaluator applies to the session. The session is then neither passed nor failed."
    ))
    evaluations: dict[str, EvaluationEvidence]
    reply: JsonValue
    cost_usd: Decimal | None


class ReplayEvidence(CaseEvidence):
    input: JsonValue = Field(default=None, description="The original input of the Replay's result session.")


class EvidencePage(BaseModel):
    total: int
    remaining: int
    next_offset: int | None = Field(description="Position in the Run's full Replay order for the next page.")


class RunDetail(RunSummary):
    loop_id: str
    experiment_number: int
    evidence: list[ReplayEvidence] | None
    failed_count: int = Field(description="Total failed Replays in the Run, across all pages.")
    failed_cases: list[ReplayEvidence] = Field(description=(
        "Failed Replays in an unpaged response. In paged responses the Replay rows are in evidence."
    ))
    evidence_page: EvidencePage | None = None
    oversized_replay_id: str | None = Field(
        default=None, description="Replay at this page's offset that must be read through the Replay chunk route.",
    )


class ReplayChunk(BaseModel):
    replay_id: str
    offset: int
    text: str = Field(description="Concatenate chunks in offset order to reconstruct the Replay JSON.")
    revision: str = Field(description="Pass this revision with every continuation offset.")
    total_characters: int
    next_offset: int | None


class RemovedEvaluator(BaseModel):
    evaluator: str
    reason: str


class ExperimentSession(BaseModel):
    """One session of the cohort in one Experiment."""

    session_id: str
    counts: bool = Field(description="False when no evaluator applies to the session. The session is then not in "
                                     "the mean, and it has no passes, pass^k or group.")
    passes: int | None = Field(description="The complete Runs of the Experiment in which the session passed.")
    runs: int = Field(description="The complete Runs of the Experiment so far.")
    pass_k: Decimal | None = Field(description=(
        "C(passes, k) / C(n, k), to four decimal places. Null until the Experiment has its n complete Runs."
    ))
    group: SessionGroup | None = Field(description="Null until the Experiment has its n complete Runs, and for a "
                                                   "session that does not count.")
    cost_usd: Decimal = Field(description=(
        "The cost of the session, including recovered costs, added up over collected Runs of the Experiment with "
        "a cost for it. This includes incomplete Runs and confirmation Runs. It decides nothing."
    ))
    cost_runs: int = Field(description="The Runs behind `cost_usd`.")
    control_cost_usd: Decimal = Field(description="`cost_usd` of the session in the Control Experiment.")
    control_cost_runs: int = Field(description="The Runs behind `control_cost_usd`.")


class ExperimentSummary(BaseModel):
    number: int
    name: str
    experiment_id: str | None
    base_experiment: int | None = Field(
        default=None, description="The base's Loop-local Experiment number. Zero refers to Control, which has no base.",
    )
    base_rationale: str | None = Field(default=None, description="Why the proposer chose this base.")
    override: dict[ChangeType, str] = Field(description="The prompt and model override sent to Kitaru.")
    system_prompt_omitted: bool = Field(default=False, description="Compact status omitted the system prompt from override.")
    proposed_edit: dict[ChangeType, str] | None = Field(
        default=None, description="The single prompt or model edit proposed for this Experiment. Null for Control or legacy Experiments.",
    )
    proposed_system_prompt_omitted: bool = Field(
        default=False, description="Compact status omitted the proposed system prompt for this Experiment.",
    )
    change: str
    state: ExperimentState = Field(description=(
        "`running` until the Experiment has its first n complete Runs. Then `complete` when it gets no "
        "confirmation (the Control Experiment, or a mean below the target), or `confirming` when its mean "
        "reaches the target and it gets n confirmation Runs. After those, `passed` when the mean of the "
        "confirmation Runs alone also reaches the target, else `not_passed`. `incomplete` when two incomplete "
        "Runs in a row ended an Experiment after the Control Experiment, also during its confirmation: it counts "
        "for the limit on Experiments, and its change cannot be tried again."
    ))
    mean: Decimal | None = Field(description=(
        "The mean pass^k of the first n complete Runs over the sessions that count, before target-comparison rounding. Null "
        "until the Experiment has its first n complete Runs."
    ))
    confirmation_mean: Decimal | None = Field(description=(
        "The mean pass^k of the n confirmation Runs alone, before target-comparison rounding. Null until the Experiment has "
        "its n confirmation Runs, and for an Experiment that gets no confirmation."
    ))
    sessions: list[ExperimentSession] = Field(description=(
        "Each session of the cohort, in cohort order, with the numbers of the first n complete Runs."
    ))
    worse_sessions: list[str] | None = Field(description=(
        "The sessions that passed in fewer of the first n complete Runs than in the n Runs of the Control "
        "Experiment, in cohort order. They decide nothing. Null until the Experiment has its first n complete Runs. "
        "Empty for the Control Experiment."
    ))
    runs: list[RunSummary]
    removed_evaluators: list[RemovedEvaluator] = Field(default_factory=list, description=(
        "Only for the Control Experiment: each evaluator that applies to no session, with the reason. The list "
        "can grow while the Control Experiment runs, and it is kept when the Loop ends there. The Loop removes "
        "these evaluators from its settings only when it goes on after the Control Experiment: then they do not "
        "run in later Runs."
    ))


class ExperimentRetryNotice(BaseModel):
    differing_fields: list[Literal["change", "estimate_usd", "base_rationale"]]
    message: str


WORKER_WARNINGS = (
    "Warnings to show the person: each names a live worker outside this Loop that can take its tasks (sc-578). "
    "The Loop continues. Empty when there is none, when the Loop has ended, when the executor is not `fargate`, "
    "or when the worker list could not be read."
)


class ExperimentAccepted(BaseModel):
    experiment_id: str
    base_experiment: int | None = Field(description="The base's Loop-local Experiment number. Zero refers to Control.")
    base_rationale: str | None = None
    notice: ExperimentRetryNotice | None = Field(
        default=None, description="Present when a repeated proposal supplies a different summary, estimate, or base rationale.",
    )
    warnings: list[str] = Field(default_factory=list, description=WORKER_WARNINGS)


class WinningChange(BaseModel):
    experiment: int
    experiment_id: str | None
    override: dict[ChangeType, str]
    change: str
    mean: Decimal | None = Field(description=(
        "The mean pass^k of the first n complete Runs, before target-comparison rounding. It reached the target."
    ))
    confirmation_mean: Decimal | None = Field(description=(
        "The mean pass^k of the n confirmation Runs alone, before target-comparison rounding. It also reached the target. "
        "Each mean is null only when the Experiment does not have those Runs."
    ))


class BestExperiment(BaseModel):
    experiment: int
    experiment_id: str | None
    override: dict[ChangeType, str]
    system_prompt_omitted: bool = Field(default=False, description="Compact status omitted the system prompt from override.")
    change: str
    mean: Decimal = Field(description=(
        "The mean pass^k over each complete Run of the Experiment, its confirmation Runs too, before target-comparison rounding."
    ))
    runs: int = Field(description="The complete Runs behind `mean`.")
    control_mean: Decimal = Field(description="The mean pass^k of the Control Experiment, before target-comparison rounding.")
    control_runs: int = Field(description="The complete Runs behind `control_mean`.")


BEST_EXPERIMENT = (
    "The Experiment with the highest mean over all of its complete Runs, when that mean is higher than the mean of the "
    "Control Experiment. Only an Experiment with its first n complete Runs counts, and on a tie the earlier "
    "Experiment is the best. A running Loop and a Loop that ended as `budget_reached` or `max_experiments` "
    "name it. It is not a winner. Null after `passed` and `already_passing` (see `winner`), and after `error`, "
    "`stopped_by_user` and `stopped_idle`, because the Loop did not finish."
)
NO_EXPERIMENT_DID_BETTER = (
    "True when the Loop names a best Experiment by its outcome, at least one Experiment after the Control "
    "Experiment has its first n complete Runs, and none has a mean higher than the mean of the Control Experiment."
)


class Spend(BaseModel):
    recorded_usd: Decimal
    accounted_usd: Decimal
    repriced_usd: Decimal = Field(description="Model-call costs calculated by the backend across collected Runs.")
    judge_estimate_usd: Decimal = Field(default=Decimal(0), description="Estimated Judge cost across collected Runs.")
    judge_recorded_usd: Decimal = Field(default=Decimal(0), description="Judge cost priced from reported usage across collected Runs.")
    judge_cost_unknown: list[str] = Field(default_factory=list, description="Evaluator references with unknown Judge cost across collected Runs.")
    budget_usd: Decimal


class RunCount(BaseModel):
    used: int
    max: int = Field(description="Maximum complete Runs from the settings. Incomplete retries can make used exceed this projection.")


class LoopNext(BaseModel):
    action: NextAction
    runs: int
    recorded_cost_usd: Decimal
    accounted_cost_usd: Decimal
    experiment: int | None = None
    run_id: str | None = None
    reason: str | None = None


class SessionScore(BaseModel):
    session_id: str
    group: SessionGroup | None = Field(description="Null when no evaluator applies to the session. The session is "
                                                   "then not in the mean.")


CHANGE_PREVIEW_LIMIT = 1200
ChangePreview = Annotated[str, Field(max_length=CHANGE_PREVIEW_LIMIT)]


class EvaluationPreview(EvaluationEvidence):
    explanation: ChangePreview | None
    explanation_truncated: bool


class ChangeSample(CaseEvidence):
    run_number: int
    input: ChangePreview | None
    input_truncated: bool
    reply: ChangePreview | None
    reply_truncated: bool
    evaluations: dict[str, EvaluationPreview]


class FailedChangeSample(ChangeSample):
    failed_runs: int
    scored_runs: int


class ProposalRunEvidence(BaseModel):
    experiment_number: int
    run_number: int
    run_id: str
    sessions: list[RunSession]
    failed_cases: list[ReplayEvidence]
    evidence_page: EvidencePage


class ProposalBase(BaseModel):
    experiment_number: int
    system_prompt: str | None
    model: str | None
    system_prompt_omitted: bool = False
    system_prompt_from_experiment: int | None = Field(
        default=None, description="Experiment whose identical prompt is included elsewhere in this status reply.",
    )


class TriedOverride(TypedDict, total=False):
    model: str
    system_prompt: str
    system_prompt_omitted: bool


class NeedsChange(BaseModel):
    experiment: int
    base_experiment: int
    system_prompt: str | None = Field(description="The exact system prompt of the recommended base when included.")
    system_prompt_omitted: bool = False
    model: str | None
    mean: Decimal | None = Field(description="Mean pass^k over the base Experiment's first n complete Runs, before target-comparison rounding.")
    sessions: list[SessionScore]
    allowed_changes: list[ChangeType]
    allowed_models: list[str]
    overrides_tried: list[TriedOverride] = Field(description=(
        "Previously tried edits in Experiment order, starting at Experiment 1. Full status caps prompt previews "
        "at 1,200 characters. Compact status marks an omitted prompt with system_prompt_omitted."
    ))
    failed_cases: list[FailedChangeSample]
    passing_cases: list[ChangeSample]
    idle_deadline: datetime | None
    latest_run: ProposalRunEvidence | None = None
    eligible_bases: list[ProposalBase] = Field(
        description="Eligible Experiments and their exact prompts when included. Verdicts are in experiments[].runs.",
    )



class LoopListItem(LoopSummary):
    """One row of the Loop list. It has what the dashboard list shows, so the list needs no other call."""

    hypothesis: str | None
    experiments: int = Field(description="The number of Experiments of the Loop. The Control Experiment counts.")
    control_mean: Decimal | None = Field(
        description="The Control Experiment's mean pass^k before target-comparison rounding. Null until scored.",
    )
    winner_mean: Decimal | None = Field(
        description="The Winner's initial mean pass^k before target-comparison rounding. Null until the Loop passes.",
    )
    spend: Spend
    next_action: NextAction | None = Field(
        description="The next action of a running Loop, as in the status call. Null for a Loop at an end state.",
    )


class LoopList(BaseModel):
    items: list[LoopListItem]
    next_cursor: str | None


class LoopTaskStatus(BaseModel):
    state: Literal["none", "starting", "alive", "start_failed"]
    failed_starts: int
    failed_start_limit: int
    message: str | None


class LoopSetup(LoopSettings):
    rigor: Rigor | None = None
    k: PositiveCount
    target: Target | None = Field(default=None, description="The absolute Target, when supplied.")
    effective_target: Target | None = Field(description=(
        "The Target that the Loop compares with. Null until the Control Experiment is scored when the Target is relative."
    ))


DraftPrState = Literal["opened", "not_created", "failed"]
# A segment of only dots (`..`) is a step in the path and not a name, so the repo needs one other character.
DRAFT_PR_URL = r"^https://github\.com/[A-Za-z0-9][A-Za-z0-9_-]*/\.*[A-Za-z0-9_-][A-Za-z0-9._-]*/pull/[1-9][0-9]*$"


class DraftPrRecord(BaseModel):
    """This is the report of the coding agent of the Loop owner on the Draft PR. The backend checks only its
    form, because it has no GitHub credential (ADR 0011 point 16)."""

    state: DraftPrState = Field(description=(
        "`opened`: the draft PR exists. `not_created`: a draft PR must not be made, for example because the Winner "
        "has no prompt change. `failed`: an error that a later try can pass. `opened` and `not_created` are final."
    ))
    reason: Nonempty | None = Field(default=None, description=(
        "Why there is no draft PR. Necessary for `not_created` and `failed`. An `opened` record has none."
    ))
    branch: str | None = Field(default=None, description=(
        "The branch of the draft PR: `evalve-loop-<loop_id>`. Necessary for `opened`."
    ))
    commit: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{40}$", description=(
        "The commit at the head of the branch: 40 hexadecimal characters. Necessary for `opened`."
    ))
    url: str | None = Field(default=None, pattern=DRAFT_PR_URL,
                            description=(
        "The draft PR: `https://github.com/<owner>/<repo>/pull/<number>`. Necessary for `opened`."
    ))


class DraftPrReport(DraftPrRecord):
    model_config = ConfigDict(extra="forbid")

    @field_validator("reason")
    @classmethod
    def _no_nul_in_reason(cls, reason: str | None) -> str | None:
        # PostgreSQL refuses a jsonb text with the NUL character, so the store cannot hold this reason.
        if reason is not None and "\x00" in reason:
            raise ValueError("The reason has a NUL character.")
        return reason


class BenchmarkTaskAttempt(BaseModel):
    attempt: PositiveCount
    task_arn: str | None
    state: str
    created_at: datetime
    first_poll_at: datetime | None


class LoopDetail(LoopSummary):
    benchmark_task_attempts: list[BenchmarkTaskAttempt] | None = Field(
        default=None, description="Task attempts for an authenticated owner polling in benchmark mode.",
    )
    task_size: LoopTaskSize
    loop_task: LoopTaskStatus | None = None
    setup: LoopSetup = Field(description="Loop settings. Once resolved, the control fields report the recorded baseline.")
    next: LoopNext | None
    needs: NeedsChange | None
    spend: Spend
    runs: RunCount
    experiments: list[ExperimentSummary]
    winner: WinningChange | None
    best_experiment: BestExperiment | None = Field(description=BEST_EXPERIMENT)
    no_experiment_did_better: bool = Field(description=NO_EXPERIMENT_DID_BETTER)
    warnings: list[str] = Field(
        default_factory=list, description=(
            "Warnings to show the person. The Loop continues. Two kinds: (1) each live worker outside this Loop "
            "that can take its tasks (sc-578), none when the Loop has ended, when the executor is not `fargate`, "
            "or when the worker list could not be read; (2) each evaluator whose Judge cost is unknown at "
            "Preflight or in a collected Run, whose cost is not included in the spend (sc-699)."
        ),
    )
    source_commit: str | None = Field(default=None, description=(
        "The commit that the pinned agent version was built from: 40 hexadecimal characters. Null when the agent "
        "version records no valid commit, and for a Loop that was stored before this field."
    ))
    agent_name: str | None = Field(default=None, description=(
        "The name of the agent at the start of the Loop. Null for a Loop that was stored before this field."
    ))
    draft_pr: DraftPrRecord | None = Field(default=None, description=(
        "The stored report on the Draft PR. Null until the coding agent of the Loop owner reports. Thus it stays "
        "null for a Loop that is not `passed` or that did not ask for a draft PR. The Loop stays `passed` for "
        "each report."
    ))


class WorstCase(BaseModel):
    runs: int = Field(description="Maximum complete Runs: n * (1 + 2 * max_experiments). Incomplete retries do not count.")
    estimated_cost_usd: Decimal = Field(
        description="Planning estimate: runs times the initial Control Run estimate, independent of the budget. "
        "The Control estimate uses recorded costs after filling missing model-call prices and includes the Judge cost estimate. "
        "Excludes incomplete retries and AWS infrastructure. Later prompts and models can cost more.",
    )


class LoopStarted(LoopDetail):
    worst_case: WorstCase


class LoopReport(LoopSummary):
    spend: Spend
    runs: RunCount
    winner: WinningChange | None
    best_experiment: BestExperiment | None = Field(description=BEST_EXPERIMENT)
    no_experiment_did_better: bool = Field(description=NO_EXPERIMENT_DID_BETTER)


class TaskPoll(BaseModel):
    """The poll of a Supervisor. A later contract version can add a field, and the backend must
    then refuse the version, not the body. Thus this body permits fields that it does not know."""

    # The limit is the size of the column. The backend stores a version that it refuses.
    contract_version: Annotated[StrictInt, Field(ge=0, le=2**31 - 1)]
    last: StrictBool = False


class Assignment(BaseModel):
    run_id: str
    job_id: str
    worker_id: str
    worker_token: str


class TaskPollReply(BaseModel):
    run_deadline: datetime | None
    assignments: list[Assignment]
