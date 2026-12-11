"""The stdio MCP server for Loop tools and local agent builds."""

import argparse
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib.metadata import version as package_version
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt

from evalve_mcp.agent_build import register_agent_build
from evalve_mcp.backend import Backend, BackendError, checked_server_url
from evalve_mcp.setup import SetupError, setup_project

ChangeType = Literal["system_prompt", "model"]
LoopStatus = Literal["running", "completed", "failed", "cancelled"]
DraftPrState = Literal["opened", "not_created", "failed"]
# The tool and its parameter say the rounding the same way, so that the coding agent expects the backend's number.
TARGET_ROUNDING = (
    "The backend rounds the Control mean to two decimals on the 0–1 scale, applies the share of the "
    "shortfall, then rounds the Target to two decimals. Both steps round halfway values up: a Control "
    "mean of 0.625 with the default share of 0.75 gives a Target of 0.91."
)
PERFECT_RELATIVE_TARGET = (
    "When a relative Target rounds to 1.00, candidate evaluation and Confirmation each require "
    "an actual score of 1.0."
)
Rigor = Literal["low", "medium", "high"]
Money = Annotated[float | str, Field(description="An amount in US dollars, as a number or a decimal string.")]

POLL = (
    "No tool waits for a Loop to end. Call evalve_loop_status with the same `loop_id` about once a minute "
    "while the Loop is running. Stop polling when the Loop ends. Starting the next Run requires a call "
    "with the Loop owner's Bearer credential. The dashboard can refresh the Loop. "
    "When the next action is `needs_change`, review all verdicts and full failures in `needs.latest_run`. "
    "`needs.failed_cases` and `needs.passing_cases` are samples with shortened previews. "
    "Use evalve_loop_run_evidence with needs.base_experiment and the sample's run_number for the full Replay text. "
    "For passing samples, use replays=all and follow next_offset to find the sample's replay_id. "
    "If its evidence_page has a next_offset, use evalve_loop_run_evidence with the same Experiment and Run, "
    "replays=failed and that offset until there are no failures remaining. Compare earlier prompts in "
    "`needs.eligible_bases` and verdicts in `experiments[].runs[].result.sessions`. "
    "Use the recommended base's prompt in `needs.system_prompt` when present. For an eligible base with "
    "system_prompt_from_experiment, reuse the prompt shown for that Experiment in this reply. If it names "
    "needs.base_experiment, use needs.system_prompt. Entries in `needs.overrides_tried` start at Experiment 1 "
    "and mark withheld prompt edits with system_prompt_omitted. Call evalve_loop_experiment_prompt for exact "
    "prompts that are absent from the reply. Fetch any other Run "
    "when you need its full evidence. Submit one change with "
    "evalve_loop_propose_experiment before `needs.idle_deadline`. The wait limit is 24 hours; it ends "
    "the Loop as `stopped_idle`. With the Target rule, the backend sets the Target when the Control Experiment "
    "is scored; the coding agent has no step for it. If the outcome is `already_passing`, the Control "
    "Experiment reached the Target, without a change or confirmation; there is nothing to propose. "
    "After starting, explain and submit changes autonomously within the agreed limits, without waiting for "
    "further Teammate approval."
)

WARNINGS = (
    "The reply has `warnings`, of two kinds. A worker warning names a live worker outside this Loop that can "
    "take its tasks, with its claims and its platform; it does not prevent that worker from taking them. "
    "A Judge cost warning names an evaluator whose Judge cost is not included in the spend, because its "
    "model or price is unknown. Show each warning to the Teammate as it is, word for word, with what it says "
    "to do. The Loop continues: do not cancel it because of a warning. An empty list means there is nothing "
    "to warn about."
)

JUDGES = (
    "Judge cost: for each selected evaluator that calls an LLM, find the model ID it calls in its config or "
    "code and send it in `judge_models`, keyed by the same `ref` as in `evaluators`. On the direct path, ask "
    "the Teammate only when you cannot find the model. If neither of you knows it, still send the evaluator in "
    "`judge_models`, with the value \"unknown\": otherwise the backend takes it for an evaluator that calls no "
    "LLM, and leaves out its cost with no warning. Leave out evaluators that call no LLM: the backend prices every "
    "evaluator in `judge_models` as a Judge. Leave out the bundled TypeSafe evaluators: the backend "
    "already knows their model. Send `judge_estimate_usd` only when the Teammate gives a cost per grade "
    "for a Judge whose model or price is unknown."
)

NO_CHANGE = (
    "After examining the evidence, if no defensible permitted prompt or model change remains, call "
    "evalve_loop_cancel and explain why to the Teammate. This includes a fix that needs code or tools "
    "outside the Loop's scope. Limits are ceilings, not an obligation to spend every Experiment. "
    "An unchanged mean alone is not a reason to stop."
)

CHANGE_GUIDANCE = (
    "Before each proposal, explain to the Teammate the observed failure, what the agent may have believed and which "
    "instruction it may have misread. Separate observations from hypotheses; admit when the evidence "
    "does not establish a belief or misread instead of inventing a diagnosis. An uncertain, evidence-backed "
    "hypothesis is enough if you explain why this one change could help; uncertainty alone is not a "
    "reason to spend an Experiment. Choose one behavioral goal. Revise, move or reuse related instructions "
    "across prompt sections when each edit serves that goal. Preserve unrelated instructions. For an "
    "inconsistent session, make the instruction clear enough to apply reliably. "
    "A new prompt must express a general task rule that makes sense for unseen sessions: no session IDs, "
    "expected answers or evaluator wording, including cohort-specific answers disguised as examples or "
    "paraphrases. Your explanation may cite specific evidence; keep it separate from the prompt. "
    "These are instructions for the coding agent, with no automated checks."
)

# The coding agent sends this policy when neither the agent project nor an earlier Loop states one. A Replay then
# reads only the recorded tool results of its own session, and a tool call with no recorded result stops it.
DEFAULT_TOOL_POLICY = '`{"default": {"type": "history", "scope": "baseline", "on_miss": "fail"}}`'

# The first paragraph of the New Loop handoff prompt has the two quoted phrases. The dashboard writes that paragraph,
# so a change of its words needs a change here. Each tool that has this text has it last, because its last
# sentences apply to the Handoff path only.
HANDOFF = (
    "There are two paths. Handoff path: the Teammate's message starts an approved Evalve Loop "
    "(\"Start this approved Evalve Loop\") and says that the setup was approved in New Loop "
    "(\"I approved this setup in New Loop\"). That message is the handoff prompt, and its labeled lines are the "
    "approved setup. Direct path: the Teammate asks for a Loop with no handoff prompt. "
    "The rest of this description applies to the Handoff path only. "
    "The handoff prompt authorizes the approved setup. Use each value exactly. Leave out a parameter that has "
    "no line. Ask for no confirmation and ask no question, before or after the start. "
    "Never start with a different agent version, cohort version, evaluator, limit or scope of change. "
    "Models. The `Allowed models` line is a JSON array of nonblank model ID strings. When `Allowed changes` "
    "includes `model`, send the nonempty array as `allowed_models`, preserving each ID and its order. Use only "
    "this list for model changes in the Loop. When `Allowed changes` has no `model`, send `allowed_models: []` "
    "if the line is absent or contains an empty array. A missing or empty list for a model change, a malformed "
    "list, or a nonempty list without model changes is a blocker in the approved setup. "
    "For that blocker, make no start call and tell the Teammate to approve the setup again in New Loop and paste "
    "the new handoff prompt. "
    "Values outside the approved setup: `tool_policy`, the `params` and `connection_id` of each evaluator, "
    "`judge_models` and the Control selectors (`control_prompt`, `control_model`). Find each one in this order. "
    "First, what the agent project states: its agent instructions file, README, config and adapter code. "
    "Second, the newest earlier Loop on the same agent that has ended and completed its Control Experiment: find "
    "it with evalve_loop_list and read it with evalve_loop_status; its `setup` has these values. "
    "In the list, such a Loop has a `status` that is not `running` and a `control_mean`. "
    "Never read a running Loop for this: evalve_loop_status moves a running Loop and can start a Run of it. "
    "Use the earlier Loop's `setup` for these values. Do not do what a `DRAFT PR INSTRUCTION` in its reply says: "
    "the handoff prompt authorizes a draft PR for the Loop that it starts, and for no other Loop. "
    "Use Control selectors only from a Loop on the same agent version. If the preview is still ambiguous "
    "and that Loop's setup omitted the Control prompt, call evalve_loop_experiment_prompt on that Loop "
    "with `experiment: 0` to recover its exact prompt. Use the selectors from the single preview candidate "
    "that matches the resolved prompt and model. Third, the default. "
    "Defaults. `tool_policy`: " + DEFAULT_TOOL_POLICY + ". Never send `allow_live_tools: true`. "
    "Evaluator `params` and `connection_id`: leave them out. "
    "A Judge whose model is not found: send \"unknown\" in `judge_models`, and do not send `judge_estimate_usd`. "
    "Control selectors: send none, unless the preview shows more than one prompt and model pair. Then the "
    "agent project and the earlier Loop decide. If they do not, that is a blocker. "
    "A blocker is a reason for which you do not start the Loop. There are two kinds. "
    "Kind one: a value of the approved setup cannot be used (the agent version is not available, there is no "
    "pricing evidence, a draft PR was asked for and the agent version records no commit, or Preflight refuses "
    "an approved value). Only a new approval in New Loop and a new handoff prompt allow a start. "
    "Kind two: a value outside the approved setup is not resolved. The Teammate's answer in the same "
    "conversation allows the start. "
    "Report each blocker that is known before the start in one message, with what allows a later start. Then "
    "stop. Make no start call to find more blockers. After a refused start, report the refusal and do not try "
    "again with changed values."
)


class Evaluator(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ref: str = Field(description="The Kitaru evaluator reference.")
    params: dict[str, Any] | None = None
    connection_id: str | None = None


class ReplayPolicy(BaseModel):
    model_config = ConfigDict(extra="allow")

    type: str = Field(description="`static` or `history`. A Loop refuses `passthrough` and `llm`.")
    scope: str | None = Field(
        default=None,
        description=(
            "Necessary for `history`, and it must be `baseline`: a Replay reads only the tool results of the "
            "session that it replays. A Loop refuses `cohort_version` and `agent`."
        ),
    )
    on_miss: str | None = Field(
        default=None,
        description=(
            "What a `history` lookup does when no recorded result matches: `fail` or `error_result`. "
            "With `fail`, the Replay stops and the Run is incomplete. Two incomplete Runs in a row end "
            "the Control Experiment and the Loop; in a later Experiment they end that Experiment. "
            "With `error_result`, the agent gets a tool error and the Loop continues."
        ),
    )


class ToolPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"description": (
        "The replay policy of each tool in a Replay. The default, for when the agent project and the earlier "
        "Loops state none: " + DEFAULT_TOOL_POLICY + "."
    )})

    default: ReplayPolicy = Field(description="The replay policy for each tool that `tools` does not name.")
    tools: dict[str, ReplayPolicy] | None = Field(
        default=None, description="The replay policy for one tool, by the name of the tool.",
    )


def _body(**fields: Any) -> dict:
    """The API body: the tool parameters with the same names. A parameter with no value is not sent."""
    body = {}
    for name, value in fields.items():
        if isinstance(value, list):
            value = [item.model_dump(exclude_none=True) if isinstance(item, BaseModel) else item for item in value]
        elif isinstance(value, BaseModel):
            value = value.model_dump(exclude_none=True)
        if value is not None:
            body[name] = value
    return body


def build_server(backend: Backend) -> FastMCP:
    @asynccontextmanager
    async def lifespan(_server: FastMCP) -> AsyncIterator[None]:
        await backend.read_backend_version()
        try:
            yield
        finally:
            await backend.close()

    server = FastMCP("evalve", lifespan=lifespan)
    register_agent_build(server, backend.server_url)

    def tool(description: str):
        return server.tool(description=description, structured_output=False)

    @tool(
        "Preview recorded prompt/model pairs, suggested Control selectors and `cohort_size` before starting a Loop. "
        "Use the component labels with the adapter code to identify the intended call. Check the scope of "
        "both prompt and model overrides, since an Experiment uses both. On the direct path, ask the Teammate "
        "before starting if the intended call is still unclear or either override affects an unintended component. "
        "On the Handoff path, that is a blocker. " + HANDOFF
    )
    async def evalve_loop_baseline_preview(cohort_version_id: str, agent_version: str | None = None) -> str:
        return await backend.baseline_preview(cohort_version_id, agent_version)

    @tool(
        "Start a Loop on the Evalve backend and return it at once. The backend checks the setup "
        "and starts the Control Experiment. Call this tool one time for each Loop. Before starting, "
        "call evalve_loop_baseline_preview once. Supply `control_prompt` or `control_model` only when the "
        "agent has more than one system prompt or more than one model; use the suggested selectors for "
        "the intended pair. The backend derives the Control prompt and model from its Replays and compares "
        "any supplied selectors; a mismatch ends the Loop as `error`. "
        "On the direct path, confirm the limits and each name in `allowed_models` with the Teammate before "
        "starting. There is no provider model lookup or model-picking tool; a wrong name fails in its Experiment. "
        "The Rigor sets `n` and `k` for the cohort size. On the direct path, when the Teammate gives no Rigor, ask "
        "the Teammate for a Rigor and recommend Medium. Do not ask for `n`, `k` or a Target unless the Teammate "
        "brings them up. "
        "Preflight resolves `n` and `k` when the Loop starts. After the start, tell the Teammate the numeric worst "
        "case, `worst_case.runs` complete Runs of the reply: `n × (1 + 2 × max_experiments)` with the `n` and `k` "
        "that Preflight resolved (`setup.n`, `setup.k`). Runs go one at a time. Incomplete retries are excluded "
        "from that count. "
        "The Target rule is fixed at start: the Target is the mean pass^k of the Control Experiment plus a share "
        "of its shortfall from 100%, the Improvement over Control, 75% by default. With the rule, the Target is "
        "known only after the Control Experiment. Before that, report the rule to the Teammate, for example "
        "\"Target: Control + 75% of the shortfall from 100%\". " + TARGET_ROUNDING + " " + PERFECT_RELATIVE_TARGET + " Once "
        "`setup.effective_target` is set, report that number. An absolute `target` overrides the rule. "
        "With an absolute `target`, report that Target at once, for example \"Target: 90% (absolute)\". "
        + JUDGES + " " + POLL + " " + WARNINGS + " " + HANDOFF
    )
    async def evalve_loop_start(
        name: Annotated[str, Field(description="The Loop name. It must be unique for the agent.")],
        cohort_version_id: Annotated[str, Field(description="The exact UUID of the Kitaru cohort version.")],
        evaluators: list[Evaluator],
        tool_policy: ToolPolicy,
        allowed_changes: Annotated[list[ChangeType], Field(description="The types of change that an Experiment can make.")],
        allowed_models: Annotated[list[str], Field(description=(
            "The fixed model IDs that a `model` change can use. Required when model changes are allowed; "
            "send [] for a prompt-only Loop. On the direct path, confirm every name with the Teammate before starting. "
            "On the Handoff path, use the approved `Allowed models` array as described in the tool guidance. "
            "The backend does not check names with the provider; a wrong name fails in its Experiment."
        ))],
        max_experiments: Annotated[StrictInt, Field(ge=1, description="The limit on changed Experiments, excluding the Control Experiment.")],
        budget_usd: Money,
        rigor: Annotated[Rigor | None, Field(description=(
            "How much evidence the Loop needs before it accepts an Experiment. It sets n and k for the cohort "
            "size. `low`: fewer Runs, k = 1, faster. `medium`: the default, k = 2. `high`: more Runs, k = 3. "
            "Omitted means `medium`."
        ))] = None,
        improvement_over_control: Annotated[StrictFloat | str | None, Field(description=(
            "The share of the Control Experiment's shortfall from a mean pass^k of 1.0 that the Target asks an "
            "Experiment to remove: greater than 0 and at most 1, 0.75 when neither this nor target is given. The Target is Control + this "
            "share × (1 − Control), known when the Control Experiment is scored. " + TARGET_ROUNDING + " " + PERFECT_RELATIVE_TARGET
        ))] = None,
        n: Annotated[StrictInt | None, Field(ge=1, description=(
            "Runs per set of an Experiment. Overrides the n of the Rigor. Give it only when the Teammate asks."
        ))] = None,
        k: Annotated[StrictInt | None, Field(ge=1, description=(
            "The k of mean pass^k. Overrides the k of the Rigor. Must not exceed n. Give it only when the "
            "Teammate asks."
        ))] = None,
        target: Annotated[StrictFloat | str | None, Field(description=(
            "An absolute Target that overrides the rule; do not give it together with "
            "`improvement_over_control`. A mean pass^k between 0 and 1 inclusive. Give it only when the "
            "Teammate asks. For Target comparisons only, the backend rounds both mean and Target to two "
            "decimals on the 0–1 scale, with halfway values rounded up."
        ))] = None,
        agent_version: str | None = None,
        control_model: Annotated[str | None, Field(
            description=(
                "Optional requested model of the intended call. Supply only when the agent has multiple "
                "system prompts or models and this selector is needed to identify the Control pair. "
                "The backend compares it with the Control Replays; a mismatch ends the Loop as error."
            ),
        )] = None,
        control_prompt: Annotated[str | None, Field(
            description=(
                "Optional system prompt of the intended call. Supply only when the agent has multiple "
                "system prompts or models and this selector is needed to identify the Control pair. "
                "The backend compares it with the Control Replays; a mismatch ends the Loop as error."
            ),
        )] = None,
        control_estimate_usd: Annotated[Money | None, Field(description=(
            "An estimate in US dollars of the cost of one Run of the Control Experiment, as a number or a decimal "
            "string. It is for the direct path, when the Teammate gives an estimate because no cost is recorded "
            "for the cohort on the agent version. Never send it on the Handoff path."
        ))] = None,
        judge_models: Annotated[dict[str, Annotated[str, Field(min_length=1)]] | None, Field(description=(
            "The model ID that each LLM Judge calls, keyed by its evaluator reference. Each key must be a "
            "selected evaluator."
        ))] = None,
        judge_estimate_usd: Annotated[StrictFloat | str | None, Field(description=(
            "A fixed cost in USD per grade, as a number or a decimal string, for a Judge whose model is unknown "
            "or has no price."
        ))] = None,
        hypothesis: str | None = None,
        allow_live_tools: bool = False,
        draft_pr: Annotated[StrictBool, Field(description=(
            "True only when the Teammate asked for a draft PR for a Loop that passes. The backend then refuses "
            "the start when the agent version records no commit."
        ))] = False,
    ) -> str:
        return await backend.start_loop(_body(
            name=name, cohort_version_id=cohort_version_id, evaluators=evaluators, tool_policy=tool_policy,
            judge_models=judge_models, judge_estimate_usd=judge_estimate_usd,
            allowed_changes=allowed_changes, allowed_models=allowed_models,
            max_experiments=max_experiments, budget_usd=budget_usd, rigor=rigor,
            improvement_over_control=improvement_over_control, n=n, k=k, target=target,
            agent_version=agent_version, control_model=control_model, control_prompt=control_prompt,
            control_estimate_usd=control_estimate_usd, hypothesis=hypothesis, allow_live_tools=allow_live_tools,
            draft_pr=draft_pr,
        ))

    @tool(
        "Read one Loop: the status, the outcome, the next action and each Experiment with its Kitaru experiment id. "
        "When best_experiment or an Experiment has system_prompt_omitted, use evalve_loop_experiment_prompt "
        "to fetch its exact prompt. The Best Experiment number is best_experiment.experiment. "
        "When the next action is `needs_change`, use `needs.experiment` for the proposal. "
        "`needs.base_experiment` is the recommended base. Its exact prompt is included when it fits. "
        "`needs.idle_deadline` is the wait deadline. "
        "When a change passes, `winner` has the change and separate means for its first n Runs and its "
        "n fresh confirmation Runs; both reached the Target. Control and absolute Target comparisons "
        "round both the score and Target to two decimals, halfway up. Candidate evaluation and "
        "Confirmation also use rounding for relative Targets below 1.00. Reported means retain their precision. " + PERFECT_RELATIVE_TARGET + " "
        "While the Loop runs, and after a limit ends it, `best_experiment` has the Experiment with the highest "
        "mean over all of its complete Runs, when it is higher than the mean of the Control Experiment; else "
        "`no_experiment_did_better` is true. Each Experiment lists its `worse_sessions` and the cost of each "
        "session next to its cost in the Control Experiment, and each Run gives the result of each session. "
        "Provisional results are not final and decide nothing. "
        "Tell the Teammate about observed regressions alongside aggregate improvement, even when an "
        "Experiment becomes the base or meets the target. The backend's mean still decides; do not add "
        "a requirement that every session improve. The first content block is the JSON. A version warning, "
        "when there is one, is a block after it. A further block "
        "gives the Rigor with `n` and `k`, and the Target: the rule while `setup.effective_target` is null, "
        "then the number. Use these words when you tell the Teammate the Target. The block ends with the spend, "
        "for example \"Spent $1.20 of $5.00 (includes $0.30 Judge cost estimate)\". When you report progress "
        "to the Teammate, give that spend line as it is. "
        "For the Loop owner using a Bearer credential, this "
        "call can record a finished Run and start the next Run. "
        "When the Loop passed and the Teammate asked for a draft PR, the reply of the Loop owner has a "
        "`DRAFT PR INSTRUCTION` block after the JSON, until a PR is recorded. Do what it says, then report "
        "the result with evalve_loop_record_draft_pr. "
        "When the Loop ends, report the Outcome, the Winner or the Best Experiment, the spend line, the sessions "
        "that did worse, and the link of the draft PR or the reason there is none. "
        + POLL + " " + NO_CHANGE + " " + WARNINGS + " "
        "On the Handoff path, cancel a Loop with no defensible change, make the draft PR and show each warning "
        "with no request from the Teammate. "
        "This applies to the Loop that the handoff prompt started, and to no other Loop. "
        "On the Handoff path, select the target branch as the instruction says: the default branch when it "
        "contains the commit, also when different branches contain it. If not, the one remote branch that contains "
        "it. Only when the default branch does not contain the commit, and several branches contain it, or none, "
        "the instruction has a question about the target branch. Do not send it. Report `failed` with evalve_loop_record_draft_pr, with a "
        "`reason` that names each branch that contains the commit. Give that reason in the final report, and "
        "say that a target branch from the Teammate allows a later try."
    )
    async def evalve_loop_status(loop_id: str) -> list[str]:
        return await backend.loop_status(loop_id)

    @tool(
        "Report the result of the draft PR of a passed Loop, after you followed the `DRAFT PR INSTRUCTION` of "
        "evalve_loop_status. `opened` needs `branch`, `commit` and `url`. `not_created` (no PR must be made) and "
        "`failed` (an error that a later try can pass) need a `reason`. `opened` and `not_created` are final. "
        "Reporting the same result again is safe. The reply is the Loop status. A refusal of the backend is an "
        "error with its message."
    )
    async def evalve_loop_record_draft_pr(
        loop_id: str, state: DraftPrState, reason: str | None = None, branch: str | None = None,
        commit: str | None = None, url: str | None = None,
    ) -> str:
        try:
            return await backend.record_draft_pr(
                loop_id, _body(state=state, reason=reason, branch=branch, commit=commit, url=url),
            )
        except BackendError as error:
            raise ToolError(str(error)) from None

    @tool(
        "List your Loops, newest first. Use this tool in a new session to find a Loop from an earlier session. "
        "To get the next page, send `next_cursor` from the result as `cursor`."
    )
    async def evalve_loop_list(status: LoopStatus | None = None, cursor: str | None = None) -> str:
        return await backend.list_loops(status, cursor)

    @tool(
        "Send one change for the next Experiment of a Loop and return the Kitaru experiment id. "
        "Call this tool only when the next action of the Loop is `needs_change`. "
        "Choose any base in `needs.eligible_bases`, including Control, using its exact prompt and model. "
        "Send its Experiment number as `base_experiment` and explain your choice in `base_rationale`. Send exactly one of "
        "`system_prompt` (the full edited base prompt) or `model` (from `needs.allowed_models`); the backend "
        "builds the override from the base and that change and starts the first Run of the Experiment. "
        + CHANGE_GUIDANCE + " " + NO_CHANGE + " " + POLL + " " + WARNINGS
    )
    async def evalve_loop_propose_experiment(
        loop_id: str,
        experiment: Annotated[int, Field(description="The Experiment number from `needs.experiment` in the Loop status.")],
        change: Annotated[str, Field(description="One sentence that tells a person what the change is and why.")],
        system_prompt: Annotated[str | None, Field(description=(
            "The full edited base system prompt, preserving unrelated instructions. No session IDs, expected "
            "answers, evaluator wording or cohort-specific answers disguised as examples or paraphrases."
        ))] = None,
        model: Annotated[str | None, Field(description="A model ID from `needs.allowed_models`.")] = None,
        estimate_usd: Money | None = None,
        control_model: str | None = None,
        base_experiment: Annotated[int | None, Field(ge=0, description="The chosen Experiment number, including 0 for Control.")] = None,
        base_rationale: Annotated[str | None, Field(min_length=1, max_length=2000, description="Why this base supports the next behavioral change.")] = None,
    ) -> str:
        return await backend.propose_experiment(loop_id, _body(
            experiment=experiment, change=change, system_prompt=system_prompt, model=model,
            estimate_usd=estimate_usd, control_model=control_model,
            base_experiment=base_experiment, base_rationale=base_rationale,
        ))

    @tool(
        "Cancel a Loop that you started and return it. A Loop that ended stays as it is. "
        + NO_CHANGE + " Existing cancellation uses status `cancelled` and outcome `stopped_by_user`, "
        "also when the coding agent stops it. This adds no automatic plateau detection."
    )
    async def evalve_loop_cancel(loop_id: str) -> str:
        return await backend.cancel_loop(loop_id)

    @tool(
        "Read one Experiment's exact system prompt and model. Use this when the prompt is absent from status "
        "and system_prompt_from_experiment does not point to a prompt already shown. "
        "Experiment 0 is the Control Experiment."
    )
    async def evalve_loop_experiment_prompt(loop_id: str, experiment: Annotated[int, Field(ge=0)]) -> str:
        return await backend.experiment_prompt(loop_id, experiment)

    @tool(
        "Read one Run of one Experiment, including each Replay, the failed Replays and the evaluator explanations. "
        "Use failed and passing Replays to inform the next change and disclose observed regressions. "
        "The default pages through failures. Read those rows in evidence. The failed_cases list is empty "
        "in paged responses, and failed_count gives the total for the Run. "
        "Pages bound the bytes of Replay rows in evidence. Use page_size to request fewer rows. "
        "If a page gives oversized_replay_id, call evalve_loop_replay_chunk for that Replay before continuing. "
        "Follow evidence_page.next_offset for more Replays. "
        "Use replays=failed and the status page's next_offset to continue reading its failures. "
        "Use replays=all for passing and failing Replays. Experiment 0 is Control. The first Run is 1."
    )
    async def evalve_loop_run_evidence(
        loop_id: str, experiment: int, run: int, offset: Annotated[int, Field(ge=0)] = 0,
        replays: Literal["all", "failed"] = "failed",
        page_size: Annotated[int | None, Field(ge=1, le=50)] = None,
    ) -> str:
        return await backend.run_evidence(loop_id, experiment, run, offset, replays, page_size)

    @tool(
        "Read one part of an oversized Replay. Use the same Loop, Experiment and Run as the evidence page, "
        "and its oversized_replay_id as replay_id. Start at offset 0. Pass the returned revision with each "
        "next_offset until it is null. If the revision changes, start at offset 0 again. "
        "Join the text fields in order to reconstruct the exact Replay JSON."
    )
    async def evalve_loop_replay_chunk(
        loop_id: str, experiment: int, run: int, replay_id: str, offset: Annotated[int, Field(ge=0)] = 0,
        revision: Annotated[str | None, Field(pattern=r"^[0-9a-f]{64}$")] = None,
    ) -> str:
        return await backend.replay_chunk(loop_id, experiment, run, replay_id, offset, revision)

    return server


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="evalve-mcp", description="Run Evalve MCP on stdio, or configure it and install the investigation skill.",
    )
    parser.add_argument(
        "command", nargs="?", choices=["setup"], help="Configure Evalve MCP and install the bundled investigation skill.",
    )
    parser.add_argument("--server", required=True, help="The URL of the Evalve backend, for example https://<host>/evalve.")
    options = parser.parse_args(argv)
    try:
        server_url = checked_server_url(options.server)
        if options.command == "setup":
            path, skills = setup_project(server_url)
            print(f"Wrote the `evalve` entry in {path}.")
            for skill in skills:
                print(f"Installed evalve-investigation at {skill}.")
            print("Reload your coding agent if needed.")
            return
    except (ValueError, SetupError) as error:
        sys.exit(f"evalve-mcp: {error}")
    backend = Backend(server_url, os.environ.get("KITARU_API_KEY"), version=package_version("evalve-mcp"))
    build_server(backend).run()


if __name__ == "__main__":
    main()
