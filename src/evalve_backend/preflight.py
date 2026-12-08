"""The checks before a Loop starts: the HTTP version of `preflight` in the evalve-loop `loop.py`.

Preflight reads the cohort, the agent version, the evaluators and the costs from Kitaru, with the
caller's key. It refuses a setup that cannot run, before anything is spent. What it finds is stored
with the Loop, so later steps read it from the store and do not ask Kitaru again.

It refuses a setup that asks for a draft PR when the agent version records no commit, and it stores the
commit and the name of the agent for the Loop status.

With the executor `fargate`, it then refuses a setup that cannot run on a Loop task, in this order: an
agent version with no agent image, a contract version of the Supervisor that the backend does not
support, an evaluator that needs a key and has no connection, and an agent image that is not in the
repository. Only the last check asks AWS. The preflight stores neither the digest nor the contract
version: each start of a Loop task reads the agent version again.
"""

from __future__ import annotations

import hashlib
import uuid
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal

from evalve_backend import loop_rules, loop_tasks
from evalve_backend.agent_images import AgentImageRepository
from evalve_backend.auth import Account
from evalve_backend.control_baseline import recorded_calls
from evalve_backend.kitaru_api import KitaruApi, KitaruNotFound, KitaruRejected
from evalve_backend.loop_steps import PreflightRejected, PreparedStart
from evalve_backend.pricing import fill_session_cost, is_typesafe, judge_cost, newest_jev
from evalve_backend.store import RunPlan


def run_spec_hash(version: dict) -> str:
    """The fingerprint of what a Run executes. A change between Runs makes the Loop fail."""
    spec = {"run_spec": version.get("run_spec"), "capabilities": version.get("capabilities")}
    return hashlib.sha256(loop_rules.compact(spec).encode()).hexdigest()


async def _read(call, missing: str):
    try:
        return await call
    except KitaruNotFound:
        raise PreflightRejected(missing) from None
    except KitaruRejected as error:
        raise PreflightRejected(f"Kitaru refused a preflight read ({error.describe()})") from None


async def _agent(api: KitaruApi, agent_id: str) -> dict:
    return await _read(api.get_agent(agent_id), "The cohort's agent was not found.")


async def _agent_version(api: KitaruApi, cfg: dict, agent_id: str, members: list[dict],
                         agent: dict | None = None) -> dict:
    """The agent version that the Loop replays. Only an `agent_version` in the setup needs the agent, for
    its name. A caller that has read the agent gives it."""
    versions = await _read(api.list_agent_versions(agent_id), "The cohort's agent was not found.")
    if cfg.get("agent_version"):
        name, number = loop_rules.version_ref(cfg["agent_version"])
        if agent is None:
            agent = await _agent(api, agent_id)
        if name not in (agent_id, agent["name"]):
            raise PreflightRejected("Choose a runnable agent_version that belongs to the cohort's agent.")
        version = next((v for v in versions if v["version"] == number), None)
        if version is None:
            raise PreflightRejected(f"Agent version {cfg['agent_version']} was not found.")
    else:
        recorded = {session.get("agent_version_id") for session in members}
        if len(recorded) != 1 or None in recorded:
            raise PreflightRejected("The cohort has mixed or missing recorded versions. Set agent_version.")
        version = next((v for v in versions if v["id"] in recorded), None)
        if version is None:
            raise PreflightRejected("The cohort's recorded version is unavailable for replay. Set agent_version.")
    if version["agent_id"] != agent_id or not version.get("run_spec"):
        raise PreflightRejected("Choose a runnable agent_version that belongs to the cohort's agent.")
    return version


async def _cohort_members(api: KitaruApi, cohort_version_id: str) -> tuple[str, list[dict]]:
    cohort_version = await _read(api.get_cohort_version(cohort_version_id), "The cohort version was not found.")
    cohort = await _read(api.get_cohort(cohort_version["cohort_id"]), "The cohort was not found.")
    members = await _read(api.list_cohort_sessions(cohort_version_id), "The cohort version was not found.")
    if not members or len({m["id"] for m in members}) != cohort_version["session_count"]:
        raise PreflightRejected("Could not read the complete nonempty cohort membership.")
    return cohort["agent_id"], members


async def inspect_baseline(api: KitaruApi, cohort_version_id: str, agent_version: str | None) -> dict:
    """Suggest selectors using the cohort's recorded sessions on the version that will run."""
    agent_id, members = await _cohort_members(api, cohort_version_id)
    version = await _agent_version(api, {"agent_version": agent_version}, agent_id, members)
    pairs: dict[tuple[str, str], set[str]] = {}
    sessions_with_pairs = 0
    for member in members:
        if member.get("agent_version_id") != version["id"]:
            continue
        try:
            nodes = await api.list_session_nodes(member["id"])
        except KitaruNotFound:
            continue
        found = False
        for prompt, model, component in recorded_calls(nodes):
            if model is None:
                continue
            found = True
            components = pairs.setdefault((prompt, model), set())
            if component is not None:
                components.add(component)
        sessions_with_pairs += found

    prompts = Counter(prompt for prompt, _model in pairs)
    models = Counter(model for _prompt, model in pairs)
    candidates = []
    for (prompt, model), components in sorted(pairs.items()):
        selectors = {}
        if len(pairs) > 1:
            if prompts[prompt] == 1:
                selectors = {"control_prompt": prompt}
            elif models[model] == 1:
                selectors = {"control_model": model}
            else:
                selectors = {"control_prompt": prompt, "control_model": model}
        candidates.append({"system_prompt": prompt, "requested_model": model,
                           "components": sorted(components), "selectors": selectors})
    return {"agent_version": f"{agent_id}@{version['version']}", "cohort_size": len(members),
            "sessions_with_pairs": sessions_with_pairs, "candidates": candidates}


async def _evaluators(api: KitaruApi, cfg: dict, agent_id: str) -> tuple[list[dict], list[dict]]:
    """The evaluator specs of the Loop, and the evaluator of Kitaru for each spec, in the same order."""
    specs, parents = [], []
    for evaluator in cfg["evaluators"]:
        ref = evaluator["ref"]
        name, number = loop_rules.version_ref(ref)
        parent = await _read(api.find_evaluator(name), f"Evaluator {name} was not found.")
        if parent is None:
            raise PreflightRejected(f"Evaluator {name} was not found.")
        if parent.get("agent_id") not in (None, agent_id):
            raise PreflightRejected(f"Evaluator {ref} belongs to a different agent.")
        pinned = await _read(api.get_evaluator_version(parent["id"], number), f"Evaluator version {ref} was not found.")
        specs.append({
            "evaluator": parent["name"], "version": number, "version_id": pinned["id"],
            "params": evaluator.get("params", {}), "connection_id": evaluator.get("connection_id"),
        })
        parents.append(parent)
    if len({spec["version_id"] for spec in specs}) != len(specs):
        raise PreflightRejected("Select each evaluator version once.")
    return specs, parents


async def _estimate(api: KitaruApi, cfg: dict, version: dict, members: list[dict]) -> Decimal:
    # The priced sessions estimate the whole cohort only when it ran on the version the Loop replays.
    estimates = []
    if all(member.get("agent_version_id") == version["id"] for member in members):
        costs = []
        for member in members:
            nodes = []
            if member.get("cost") is None:
                try:
                    nodes = await api.list_llm_call_nodes(member["id"])
                except KitaruRejected:
                    continue
            cost = fill_session_cost(member, nodes).total
            if cost is not None:
                costs.append(cost)
        if costs:
            total = sum(costs)
            estimates.append(total if len(costs) == len(members) else total * len(members) / len(costs))
    if cfg.get("control_estimate_usd") is not None:
        estimates.append(loop_rules.dollars(cfg["control_estimate_usd"]))
    if not estimates:
        raise PreflightRejected("No cost is recorded for this cohort on this agent version. Provide control_estimate_usd.")
    return max(estimates)


async def _check_connection(api: KitaruApi, evaluator: dict, connection_id: str | None) -> str | None:
    """Return the connection_id in the form that Kitaru writes a UUID, so the Runs send the ID that was
    checked."""
    # The workers of a Loop task claim no task that needs the key of the worker, so an evaluator with
    # no connection would wait until the deadline of the Run. Kitaru resolves the connection the same way.
    if evaluator.get("connection_schema") is None:
        return connection_id
    provider = evaluator.get("provider")
    missing = (f"The evaluator `{evaluator['name']}` needs a connection for the provider `{provider}`. "
               "Add a default connection for it, or give a `connection_id`.")
    if connection_id is not None:
        try:
            # A Kitaru ID is a UUID. The check also keeps the text of the caller out of the path.
            connection_id = str(uuid.UUID(connection_id))
        except ValueError:
            raise PreflightRejected(missing) from None
        await _read(api.get_connection(connection_id), missing)
    elif provider is None or await _read(api.find_default_connection(provider), missing) is None:
        raise PreflightRejected(missing)
    return connection_id


async def _loop_task_checks(api: KitaruApi, agent_images: AgentImageRepository, ref: str, version: dict,
                            specs: list[dict], parents: list[dict]) -> None:
    """Refuse a setup that cannot run on a Loop task. The checks of Kitaru come first, so a setup that
    they refuse makes no AWS call."""
    image = loop_tasks.agent_image(version)
    if image.digest is None:
        raise PreflightRejected(
            f"The agent version `{ref}` has no agent image. Build an agent image for it with `evalve build`.")
    if image.contract_version is None:
        raise PreflightRejected(f"The agent image of the agent version `{ref}` has no contract version of the "
                                "Supervisor. Build the agent image again.")
    if not loop_tasks.MIN_CONTRACT_VERSION <= image.contract_version <= loop_tasks.MAX_CONTRACT_VERSION:
        raise PreflightRejected(
            f"The agent image of the agent version `{ref}` uses contract version {image.contract_version} of the "
            f"Supervisor. The backend supports versions {loop_tasks.MIN_CONTRACT_VERSION} to "
            f"{loop_tasks.MAX_CONTRACT_VERSION}. Build the agent image again.")
    for spec, evaluator in zip(specs, parents):
        spec["connection_id"] = await _check_connection(api, evaluator, spec["connection_id"])
    if not await agent_images.has_image(image.digest):
        raise PreflightRejected(f"The agent image `{image.digest}` of the agent version `{ref}` is not in the "
                                "repository. Build the agent image again.")


async def preflight(api: KitaruApi, cfg: dict, account: Account, kitaru_url: str,
                    agent_images: AgentImageRepository | None = None) -> PreparedStart:
    """Check a validated Loop config against Kitaru. Raises PreflightRejected or KitaruTransient.

    With the agent image repository (the executor `fargate`), the checks of a Loop task follow.
    """
    if cfg.get("server_url") is not None and cfg["server_url"] != kitaru_url:
        raise PreflightRejected("server_url names a different Kitaru server from the one this backend uses.")
    agent_id, members = await _cohort_members(api, cfg["cohort_version_id"])
    default_n, default_k = loop_rules.rigor_runs(cfg.get("rigor", "medium"), len(members))
    n = cfg.get("n", default_n)
    k = cfg.get("k", default_k)
    try:
        loop_rules.validate_run_counts(n, k)
    except loop_rules.ConfigError as error:
        raise PreflightRejected(str(error)) from None

    agent = await _agent(api, agent_id)
    version = await _agent_version(api, cfg, agent_id, members, agent)
    spec = version["run_spec"]
    capabilities = spec.get("runtime_capabilities") or {}
    if capabilities.get("overrides") is False:
        raise PreflightRejected("The selected agent version cannot apply prompt or model overrides.")
    if capabilities.get("tool_policies") is False:
        # Live tools are refused before preflight, so every policy here needs tool policy support.
        raise PreflightRejected("The selected agent version cannot apply the configured tool policy.")
    ref = f"{agent_id}@{version['version']}"
    # The refusals name the agent version as the setup names it, so the caller knows which agent to build.
    named = cfg.get("agent_version") or ref
    commit = loop_tasks.source_commit(version)
    if cfg.get("draft_pr") and commit is None:
        # The draft PR starts at this commit, so a Loop that cannot get one must not spend on a Run. This
        # check comes before the evaluators and the estimate: a new build makes a new agent version, so
        # the caller must not first correct the setup for this one.
        raise PreflightRejected(
            f"The agent version `{named}` records no commit, so the Loop cannot get a draft PR. "
            "Build the agent version again with the tool `evalve_agent_build`.")
    evaluators, parents = await _evaluators(api, cfg, agent_id)
    evaluator_providers = {
        loop_rules.evaluator_ref(spec): parent.get("provider")
        for spec, parent in zip(evaluators, parents, strict=True)
    }
    estimate = await _estimate(api, cfg, version, members)
    judge_estimate = Decimal(0)
    judge_cost_unknown = []
    jev = newest_jev()
    judge_default_models = {
        ref: jev for ref, provider in evaluator_providers.items() if is_typesafe(provider) and jev is not None
    }
    for spec in evaluators:
        evaluator_ref = loop_rules.evaluator_ref(spec)
        evaluator = {"ref": evaluator_ref, "provider": evaluator_providers[evaluator_ref],
                     "default_model": judge_default_models.get(evaluator_ref)}
        costs = [judge_cost(member, evaluator, spec["params"], cfg) for member in members]
        judge_estimate += sum((cost for cost in costs if cost is not None), Decimal(0))
        if None in costs:
            judge_cost_unknown.append(evaluator_ref)
    estimate += judge_estimate
    if agent_images is not None:
        await _loop_task_checks(api, agent_images, named, version, evaluators, parents)

    checked = {
        "server_url": kitaru_url, "agent_id": agent_id, "agent_version": ref,
        "agent_version_id": version["id"], "run_spec_hash": run_spec_hash(version),
        "agent_name": agent["name"], "source_commit": commit,
        "cohort_version_id": cfg["cohort_version_id"], "cohort_size": len(members), "n": n, "k": k,
        "members": {m["id"]: m.get("name") or m["id"] for m in members},
        # The store keeps the preflight as jsonb, which does not keep the order of the keys of `members`.
        "member_order": [m["id"] for m in members],
        "evaluators": [f"{e['evaluator']}@{e['version']}" for e in evaluators], "evaluator_specs": evaluators,
        "evaluator_providers": evaluator_providers,
        # The jev model each TypeSafe Judge is priced with for the whole Loop (sc-699).
        "judge_default_models": judge_default_models,
        "judge_cost_unknown": sorted(judge_cost_unknown),
        "warnings": loop_rules.judge_cost_warnings(judge_cost_unknown),
        "control_estimate_usd": str(estimate),
        "requested_by": {"id": account.id, "name": account.name},
    }
    plan = RunPlan(estimate, cfg["cohort_version_id"], version["id"], datetime.now(timezone.utc))
    return PreparedStart(agent_id, checked, plan)
