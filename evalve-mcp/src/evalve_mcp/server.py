"""The stdio MCP server. Each tool calls one backend route and has no Loop rules."""

import argparse
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib.metadata import version as package_version
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, ConfigDict, Field, StrictFloat, StrictInt

from evalve_mcp.backend import Backend, checked_server_url
from evalve_mcp.setup import SetupError, write_entry

ChangeType = Literal["system_prompt", "model"]
LoopStatus = Literal["running", "completed", "failed", "cancelled"]
Money = Annotated[float | str, Field(description="An amount in US dollars, as a number or a decimal string.")]

POLL = (
    "No tool waits for a Loop to end. Call evalve_loop_status with the same `loop_id` about once a minute "
    "while the Loop is running. Stop polling when the Loop ends. Starting the next Run requires a call "
    "with the Loop owner's Bearer credential. The dashboard can refresh the Loop. "
    "When the next action is `needs_change`, read the failed Replays in `failed_cases` and call "
    "evalve_loop_propose_experiment. If the Loop waits more than 24 hours for a change, it ends as "
    "`stopped_idle`. If the outcome is `already_passing`, the agent passed without a change and "
    "there is nothing to propose."
)

# sc-578: the replies of start, status and propose carry `warnings`.
WARNINGS = (
    " The reply has `warnings`: each names a live worker outside this Loop that can take its tasks, with "
    "its claims and its platform. Show each warning to the person as it is, with what it says to do. "
    "The Loop continues: do not cancel it because of a warning. An empty list means no such worker was seen."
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
            "With `fail`, the Replay stops and the Run is incomplete. Two incomplete Runs in a row end the Loop. "
            "With `error_result`, the agent gets a tool error and the Loop continues."
        ),
    )


class ToolPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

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

    def tool(description: str):
        return server.tool(description=description, structured_output=False)

    @tool(
        "Preview baseline pairs and suggested selectors from recorded cohort sessions before starting a Loop. "
        "Use the component labels with the adapter code to identify the intended call. Check the scope of "
        "both prompt and model overrides, since a candidate sends both. Ask the user before starting if the "
        "target is still unclear or either override affects an unintended component."
    )
    async def evalve_loop_baseline_preview(cohort_version_id: str, agent_version: str | None = None) -> str:
        return await backend.baseline_preview(cohort_version_id, agent_version)

    @tool(
        "Start a Loop on the Evalve backend and return it at once. The backend checks the setup "
        "and starts the Control Experiment. Call this tool one time for each Loop. Before starting, "
        "call evalve_loop_baseline_preview once and use its suggested selectors for the intended pair. "
        "If no pair is available, the selectors can be omitted. The backend verifies them against the Control Replays. "
        + POLL + WARNINGS
    )
    async def evalve_loop_start(
        name: Annotated[str, Field(description="The Loop name. It must be unique for the agent.")],
        cohort_version_id: Annotated[str, Field(description="The exact UUID of the Kitaru cohort version.")],
        evaluators: list[Evaluator],
        tool_policy: ToolPolicy,
        allowed_changes: Annotated[list[ChangeType], Field(description="The types of change that an Experiment can make.")],
        allowed_models: Annotated[list[str], Field(description="The model IDs that a `model` change can use.")],
        max_experiments: Annotated[StrictInt, Field(ge=1, description="The limit on changed Experiments, excluding the Control Experiment.")],
        budget_usd: Money,
        n: Annotated[StrictInt | None, Field(ge=1, description="Runs per set of an Experiment. Omit for the cohort-size default.")] = None,
        k: Annotated[StrictInt, Field(ge=1, description="The k of mean pass^k. Must not exceed n.")] = 3,
        target: Annotated[StrictFloat | str | None, Field(description="Optional Target for mean pass^k, between 0 and 1 inclusive.")] = None,
        agent_version: str | None = None,
        control_model: Annotated[str | None, Field(
            description="Optional requested model of the target call. Supply it if needed to select the baseline pair.",
        )] = None,
        control_prompt: Annotated[str | None, Field(
            description="Optional system prompt of the target call. Supply it if needed to select the baseline pair.",
        )] = None,
        control_estimate_usd: Money | None = None,
        hypothesis: str | None = None,
        allow_live_tools: bool = False,
    ) -> str:
        return await backend.start_loop(_body(
            name=name, cohort_version_id=cohort_version_id, evaluators=evaluators, tool_policy=tool_policy,
            allowed_changes=allowed_changes, allowed_models=allowed_models,
            max_experiments=max_experiments, budget_usd=budget_usd, n=n, k=k, target=target,
            agent_version=agent_version, control_model=control_model, control_prompt=control_prompt,
            control_estimate_usd=control_estimate_usd, hypothesis=hypothesis, allow_live_tools=allow_live_tools,
        ))

    @tool(
        "Read one Loop: the status, the outcome, the next action and each Experiment with its Kitaru experiment id. "
        "When the next action is `needs_change`, `needs` has the failed Replays and `idle_deadline`, "
        "the time at which the wait limit ends the Loop. When a change passes, `winner` has the change. "
        "While the Loop runs, and after a limit ends it, `best_experiment` has the Experiment with the highest "
        "mean over all of its complete Runs, when it is higher than the mean of the Control Experiment; else "
        "`no_experiment_did_better` is true. Each Experiment lists its `worse_sessions` and the cost of each "
        "session next to its cost in the Control Experiment, and each Run gives the result of each session. "
        "For the Loop owner using a Bearer credential, this call can record a finished Run and start the next Run. " + POLL
        + WARNINGS
    )
    async def evalve_loop_status(loop_id: str) -> str:
        return await backend.loop_status(loop_id)

    @tool(
        "List your Loops, newest first. Use this tool in a new session to find a Loop from an earlier session. "
        "To get the next page, send `next_cursor` from the result as `cursor`."
    )
    async def evalve_loop_list(status: LoopStatus | None = None, cursor: str | None = None) -> str:
        return await backend.list_loops(status, cursor)

    @tool(
        "Send one change for the next Experiment of a Loop and return the Kitaru experiment id. "
        "Call this tool only when the next action of the Loop is `needs_change`. "
        "Send `system_prompt` or `model`. The backend starts the first Run of the Experiment. " + POLL + WARNINGS
    )
    async def evalve_loop_propose_experiment(
        loop_id: str,
        experiment: Annotated[int, Field(description="The Experiment number from `needs.experiment` in the Loop status.")],
        change: Annotated[str, Field(description="One sentence that tells a person what the change is and why.")],
        system_prompt: Annotated[str | None, Field(description="The full new system prompt.")] = None,
        model: Annotated[str | None, Field(description="A model ID from `needs.allowed_models`.")] = None,
        estimate_usd: Money | None = None,
        control_model: str | None = None,
    ) -> str:
        return await backend.propose_experiment(loop_id, _body(
            experiment=experiment, change=change, system_prompt=system_prompt, model=model,
            estimate_usd=estimate_usd, control_model=control_model,
        ))

    @tool("Cancel a Loop that you started and return it. A Loop that ended stays as it is.")
    async def evalve_loop_cancel(loop_id: str) -> str:
        return await backend.cancel_loop(loop_id)

    @tool(
        "Read one Run of one Experiment, including each Replay, the failed Replays and the evaluator explanations. "
        "Use the failed Replays to select the next change. Experiment 0 is the Control Experiment. The first Run is 1."
    )
    async def evalve_loop_run_evidence(loop_id: str, experiment: int, run: int) -> str:
        return await backend.run_evidence(loop_id, experiment, run)

    return server


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="evalve-mcp", description="Run the Evalve MCP server on stdio, or write its entry in .mcp.json.",
    )
    parser.add_argument("command", nargs="?", choices=["setup"], help="Write the `evalve` entry in ./.mcp.json.")
    parser.add_argument("--server", required=True, help="The URL of the Evalve backend, for example https://<host>/evalve.")
    options = parser.parse_args(argv)
    try:
        server_url = checked_server_url(options.server)
        if options.command == "setup":
            path = write_entry(server_url)
            print(f"Wrote the `evalve` entry in {path}.")
            return
    except (ValueError, SetupError) as error:
        sys.exit(f"evalve-mcp: {error}")
    backend = Backend(server_url, os.environ.get("KITARU_API_KEY"), version=package_version("evalve-mcp"))
    build_server(backend).run()


if __name__ == "__main__":
    main()
