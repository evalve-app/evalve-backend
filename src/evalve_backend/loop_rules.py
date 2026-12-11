"""The Loop rules: state goes in, a decision comes out. No network, SQL or file access.

Ported from evalve-ui/public/skills/evalve-loop/0.1.0/scripts/loop.py, with the changes of sc-324 (the
names) and sc-327 (the rules). The state is `experiments[].runs[].result`: `loop.py` calls an Experiment a
lap and a Run an attempt. The numbers and the result of a Loop (ADR 0010 points 26 to 29) come from here
and go out through the API only: since sc-617 no `Evalve loop:` or `Evalve result:` line goes to Kitaru.
"""

from __future__ import annotations

import copy
import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation, localcontext
from fractions import Fraction
from math import comb
from urllib.parse import urlsplit

# A Loop that waits for a change for longer than this ends as `stop_idle`.
IDLE_LIMIT = timedelta(hours=24)

# The `status` and `outcome` that the store (sc-247) records when a Loop ends. The keys are the stops
# that `decide` returns, plus a stop by a person or the agent and a broken run or Kitaru error.
# `stop_success` is not here: its outcome depends on the Experiment (see `end_state`).
END_STATES = {
    "stop_attempt_cap": ("completed", "max_experiments"),
    "stop_budget": ("completed", "budget_reached"),
    "stop_idle": ("cancelled", "stopped_idle"),
    "stop_incomplete": ("failed", "error"),
    "stop_no_evaluator": ("failed", "error"),
    "cancelled": ("cancelled", "stopped_by_user"),
    "error": ("failed", "error"),
}


# A Draft PR record with one of these states is never replaced (ADR 0011 point 20). `failed` is tried again.
FINAL_DRAFT_PR_STATES = ("opened", "not_created")
DRAFT_PR_NOT_PASSED = "The Loop is not `passed`. Only a `passed` Loop gets a draft PR."
DRAFT_PR_NOT_ASKED = "The Loop did not ask for a draft PR at its start."
DRAFT_PR_NOT_STORED = "The Loop did not take the draft PR record. Try again."


def draft_pr_report_problem(loop_id: str, report: dict) -> str | None:
    """Return what is wrong with the fields of a Draft PR report as a set, or None. `report` has no null field.

    The form of one field (the commit, the URL) is a rule of the API model. The backend does not ask GitHub.
    """
    state = report["state"]
    if state == "opened":
        if "reason" in report or not all(field in report for field in ("branch", "commit", "url")):
            return "A report with the state `opened` needs `branch`, `commit` and `url`, and has no `reason`."
    elif not report.get("reason", "").strip():
        return f"A report with the state `{state}` needs a `reason` that is not empty."
    branch = f"evalve-loop-{loop_id}"
    if report.get("branch", branch) != branch:
        return f"The branch of the draft PR of this Loop is `{branch}`."
    return None


def draft_pr_refusal(loop: dict, record: dict) -> str | None:
    """Return why the Loop cannot take this Draft PR record, or None.

    The route uses this to give the reason. The store applies the same rule again in its write, because a
    different call can change the Loop between the read and the write.
    """
    if (loop["status"], loop["outcome"]) != ("completed", "passed"):
        return DRAFT_PR_NOT_PASSED
    if loop["config"].get("draft_pr") is not True:
        return DRAFT_PR_NOT_ASKED
    saved = loop["draft_pr"]
    if saved is not None and saved != record and saved["state"] in FINAL_DRAFT_PR_STATES:
        return f"The Loop already has a draft PR record with the state `{saved['state']}`. That record is final."
    return None


NO_EVALUATOR_APPLIES = (
    "No evaluator applies to any session of the cohort. In the Runs of the Control Experiment, "
    "each evaluator gave an N/A for each session."
)
TWO_EXPERIMENTS_INCOMPLETE = "Two Experiments in a row ended because two Runs in a row could not be scored."
EVALUATOR_APPLIES_TO_NO_SESSION = (
    "It applies to no session of the cohort. In the Runs of the Control Experiment, it gave an N/A for each session."
)


class ConfigError(ValueError):
    """The Loop settings are not usable. The message says what to fix."""


def compact(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def dollars(value) -> Decimal:
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        raise ValueError(f"Invalid dollar amount: {value!r}") from None
    if not result.is_finite() or result < 0:
        raise ValueError(f"Invalid dollar amount: {value!r}")
    return result


@dataclass(frozen=True)
class SessionCost:
    kitaru: Decimal
    repriced: Decimal
    complete: bool

    @property
    def total(self) -> Decimal | None:
        return self.kitaru + self.repriced if self.complete else None


class CandidateError(ValueError):
    """The proposed change cannot be tried. The message says why."""


def config_dollars(cfg: dict, key: str) -> Decimal:
    try:
        return dollars(cfg[key])
    except ValueError as error:
        raise ConfigError(f"{key}: {error}") from None


def version_ref(ref: str) -> tuple[str, int]:
    if not isinstance(ref, str) or not re.fullmatch(r"\S(?:[^\r\n]*\S)?@[1-9][0-9]*", ref):
        raise ConfigError(f"Use an exact name@version reference, got {ref!r}.")
    name, version = ref.rsplit("@", 1)
    return name, int(version)


def validate_config(form: dict) -> dict:
    """Check the Loop settings and return a normalized copy. Raises ConfigError."""
    cfg = copy.deepcopy(form)
    for key in ("name", "cohort_version_id", "evaluators", "tool_policy", "allowed_changes",
                "max_experiments", "budget_usd"):
        if key not in cfg:
            raise ConfigError(f"Missing {key!r}.")
    cfg.setdefault("allowed_models", [])
    if cfg.get("server_url") is not None:
        server = cfg["server_url"]
        if not isinstance(server, str) or any(ch.isspace() for ch in server):
            raise ConfigError("server_url must be the Kitaru server's HTTP(S) URL.")
        try:
            target = urlsplit(server)
            valid = (
                target.scheme in ("http", "https") and target.hostname
                and target.username is None and not (target.query or target.fragment)
            )
        except ValueError:
            valid = False
        if not valid:
            raise ConfigError("server_url must be the Kitaru server's HTTP(S) URL without credentials, query, or fragment.")
        cfg["server_url"] = server.rstrip("/")
    if not isinstance(cfg["name"], str) or not re.sub(r"[^a-z0-9]+", "-", cfg["name"].lower()).strip("-"):
        raise ConfigError("Give the loop a name containing letters or numbers.")
    try:
        cfg["cohort_version_id"] = str(uuid.UUID(cfg["cohort_version_id"]))
    except (ValueError, TypeError, AttributeError):
        raise ConfigError("cohort_version_id must be the exact cohort-version UUID.") from None
    for removed in ("required_consecutive_greens", "max_runs"):
        if removed in cfg:
            raise ConfigError(f"{removed} is no longer a Loop setting.")
    cfg.setdefault("rigor", "medium")
    if cfg["rigor"] not in ("low", "medium", "high"):
        raise ConfigError("rigor must be low, medium, or high.")
    for key in ("n", "k", "max_experiments"):
        value = cfg.get(key)
        if value is None and key in ("n", "k"):
            cfg.pop(key, None)
        elif type(value) is not int or value < 1:
            raise ConfigError(f"{key} must be a positive integer.")
    if "n" in cfg and "k" in cfg:
        validate_run_counts(cfg["n"], cfg["k"])
    if cfg.get("target") is not None:
        if cfg.get("improvement_over_control") is not None:
            raise ConfigError("Give either target or improvement_over_control.")
        target = config_dollars(cfg, "target")
        if target > 1:
            raise ConfigError("target must be between 0 and 1 inclusive.")
        cfg["target"] = str(target)
        cfg.pop("improvement_over_control", None)
    else:
        cfg.pop("target", None)
        if cfg.get("improvement_over_control") is None:
            cfg["improvement_over_control"] = "0.75"
        share = config_dollars(cfg, "improvement_over_control")
        if not 0 < share <= 1:
            raise ConfigError("improvement_over_control must be greater than 0 and at most 1.")
        cfg["improvement_over_control"] = str(share)
    budget = config_dollars(cfg, "budget_usd")
    if budget <= 0:
        raise ConfigError("budget_usd must be positive.")
    cfg["budget_usd"] = str(budget)

    changes = cfg["allowed_changes"]
    if not isinstance(changes, list) or not changes or any(x not in ("system_prompt", "model") for x in changes):
        raise ConfigError("allowed_changes must contain system_prompt, model, or both.")
    models = cfg["allowed_models"]
    if not isinstance(models, list) or any(not isinstance(x, str) or not x.strip() for x in models):
        raise ConfigError("allowed_models must contain model IDs.")
    if "model" in changes and not models:
        raise ConfigError("Resolve the models available to the replay worker before allowing model changes.")
    if cfg.get("agent_version") is not None:
        version_ref(cfg["agent_version"])
    if cfg.get("control_model") is not None and (
        not isinstance(cfg["control_model"], str) or not cfg["control_model"].strip()
    ):
        raise ConfigError("control_model must be the inherited model ID.")
    evaluators = cfg["evaluators"]
    if not isinstance(evaluators, list) or not evaluators:
        raise ConfigError("Select at least one binary evaluator.")
    seen = set()
    for evaluator in evaluators:
        if not isinstance(evaluator, dict):
            raise ConfigError("Each evaluator must provide a ref and optional params.")
        ref = version_ref(evaluator.get("ref"))
        if ref in seen or not isinstance(evaluator.get("params", {}), dict):
            raise ConfigError("Evaluator references must be unique and params must be objects.")
        seen.add(ref)
    selected_refs = {evaluator["ref"] for evaluator in evaluators}
    if unselected := (cfg.get("judge_models") or {}).keys() - selected_refs:
        raise ConfigError(f"judge_models references unselected evaluators: {', '.join(sorted(unselected))}.")
    policy = cfg["tool_policy"]
    if not isinstance(policy, dict) or not isinstance(policy.get("default"), dict):
        raise ConfigError("Supply the project's replay tool policy, including its default.")
    if not isinstance(policy.get("tools", {}), dict):
        raise ConfigError("tool_policy.tools must be an object.")
    policy.setdefault("tools", {})
    if any(not isinstance(p, dict) or not p.get("type") for p in [policy["default"], *policy["tools"].values()]):
        raise ConfigError("Every replay tool policy must specify a type.")
    if cfg.get("control_estimate_usd") is not None:
        cfg["control_estimate_usd"] = str(config_dollars(cfg, "control_estimate_usd"))
    return cfg


def validate_run_counts(n: int, k: int) -> None:
    if type(n) is not int or n < 1:
        raise ConfigError("n must be a positive integer.")
    if k > n:
        raise ConfigError(f"k ({k}) must not exceed n ({n}). Choose n at least as large as k, or reduce k.")


def rigor_runs(rigor: str, cohort_size: int) -> tuple[int, int]:
    """Return the default (n, k) for the selected Rigor and cohort size."""
    if cohort_size < 10:
        presets = {"low": (3, 1), "medium": (5, 2), "high": (10, 3)}
    elif cohort_size <= 50:
        presets = {"low": (2, 1), "medium": (4, 2), "high": (6, 3)}
    else:
        presets = {"low": (2, 1), "medium": (3, 2), "high": (5, 3)}
    if rigor not in presets:
        raise ConfigError("rigor must be low, medium, or high.")
    return presets[rigor]


def complete_run_limit(cfg: dict) -> int:
    """The count excludes incomplete retries and includes Confirmation for each changed Experiment."""
    return cfg["n"] * (1 + 2 * cfg["max_experiments"])


def worst_case(cfg: dict, control_estimate: Decimal) -> dict:
    runs = complete_run_limit(cfg)
    return {"runs": runs, "estimated_cost_usd": runs * control_estimate}


def run_cost(result: dict) -> Decimal:
    return dollars(result.get("cost_usd", result["recorded_cost_usd"]))


def accounted_spend(state: dict) -> tuple[Decimal, Decimal]:
    recorded = Decimal(0)
    charged = Decimal(0)
    for experiment in state["experiments"]:
        for run in experiment["runs"]:
            if result := run["result"]:
                recorded += dollars(result["recorded_cost_usd"])
                cost = run_cost(result)
                if result["outcome"] == "incomplete" and "claimed_agent_tasks" in result:
                    claimed = result["claimed_agent_tasks"]
                    if type(claimed) is int and claimed == 0:
                        charged += dollars(result.get("judge_recorded_usd", "0"))
                        charged += dollars(result.get("judge_estimate_usd", "0"))
                        continue
                    charged += max(cost, dollars(run["estimated_cost_usd"]))
                else:
                    charged += max(cost, dollars(run["estimated_cost_usd"])) if result["cost_incomplete"] else cost
    return recorded, charged


def candidate_overrides(state: dict, change: dict) -> dict:
    """Fill the unchanged field from the recorded baseline for a candidate."""
    # Older Experiments used sparse overrides. Keep their Kitaru specs stable on retries.
    if not change or not state["preflight"].get("control_baseline_resolved"):
        return change
    return {"system_prompt": state["control_prompt"], "model": state["control_model"]} | change


def estimate_run(state: dict, override: dict) -> Decimal | None:
    # A different model needs its own estimate. The control model's historical costs
    # can also inform prompt candidates, with the largest observed run as a floor.
    model = override.get("model", state["control_model"])
    estimate = state["preflight"]["control_estimate_usd"]
    estimates = [dollars(estimate)] if estimate is not None and model == state["control_model"] else []
    for experiment in state["experiments"]:
        if experiment["override"].get("model", state["control_model"]) == model:
            for run in experiment["runs"]:
                estimates.append(dollars(run["estimated_cost_usd"]))
                if result := run["result"]:
                    estimates.append(run_cost(result))
    return max(estimates, default=None)


def decide(cfg: dict, state: dict, now: datetime | None = None, waiting_since: datetime | None = None) -> dict:
    """The next action of a Loop.

    The module reads no clock. `now` and `waiting_since` (when the last Run of the Experiment was
    collected) are given by the caller. A Loop that waits for a change for more than
    IDLE_LIMIT (the wait limit) stops as `stop_idle`. Without both times, the wait limit is not checked. A Loop in which no
    evaluator applies to any session stops as `stop_no_evaluator` before it can pass, because a Run in
    which nothing counts has no failed session.

    Two incomplete Runs in a row (SC-616, ADR 0010 point 24) stop the Loop as `stop_incomplete` in the
    Control Experiment, so a broken setup does not use up the budget. In a later Experiment they end that
    Experiment (`experiment_state` is `incomplete`): it counts for the limit on Experiments, and the Loop
    asks for the next change. Two Experiments in a row that end in this way stop the Loop as
    `stop_incomplete`. A failed start of a Loop task is not a Run, so this module does not see it.

    Each Experiment gets its n complete Runs (SC-611, ADR 0010 point 3): a failed session does not end it,
    and an incomplete Run gets a retry. Then its mean pass^k decides. The Target is absolute or derived
    from the Control score. Control and absolute Target comparisons round both values to two decimals,
    halfway up. Candidate evaluation and Confirmation also use rounding for relative Targets below
    1.00. At a relative Target of 1.00, both require an actual perfect score. Control meeting the
    Target ends as `already_passing` without Confirmation. Otherwise the first-change wait starts when the last Control Run is collected.
    A later Experiment whose mean reaches the target is
    not a pass yet: it gets n confirmation Runs (SC-613, ADR 0010 point 5), and it passes only when the mean
    of those Runs alone also reaches the target. During confirmation only the budget can stop the Loop: the
    Experiment is already counted against the limit on Experiments, and the Loop waits for no person. Below
    the target, or after a failed confirmation, the Loop asks for the next change, or stops at the limit on
    Experiments.
    """
    experiments = state["experiments"]
    experiment = experiments[-1] if experiments else None
    runs = experiment["runs"] if experiment else []
    recorded, charged = accounted_spend(state)
    summary = {
        "runs": sum(len(e["runs"]) for e in experiments), "recorded_cost_usd": str(recorded),
        "accounted_cost_usd": str(charged),
    }

    def decision(action: str, **details):
        return {**summary, "action": action, **details}

    # The final Control Run is stored while settlement applies the terminal error.
    if reason := state.get("preflight", {}).get("control_baseline_error"):
        return decision("collect", experiment=0, reason=reason)
    if runs and runs[-1]["result"] is None:
        run_id = runs[-1]["run_id"]
        return decision("collect" if run_id else "resume_start", experiment=experiment["number"], run_id=run_id)
    if (results := control_results(state)) and not any(applying_to_cohort(state, results).values()):
        # A later Run of the Control Experiment can only take more results away, so nothing can come back.
        return decision("stop_no_evaluator", reason=NO_EVALUATOR_APPLIES)
    idle = now is not None and waiting_since is not None and now - waiting_since > IDLE_LIMIT
    current = experiment_state(cfg, state, experiment["number"]) if experiment else "running"
    if current not in ("running", "confirming"):
        number = experiment["number"]
        if current == "passed":
            return decision("stop_success", experiment=number)
        if current == "complete" and number == 0:
            mean, _ = control_mean(cfg, state)
            if reaches(mean, effective_target(cfg, state)):
                return decision("stop_success", experiment=number)
        if current == "incomplete" and experiment_state(cfg, state, number - 1) == "incomplete":
            return decision("stop_incomplete", reason=TWO_EXPERIMENTS_INCOMPLETE)
        if state.get("budget_stop"):
            return decision("stop_budget", reason=state["budget_stop"])
        if charged >= dollars(cfg["budget_usd"]):
            return decision("stop_budget", reason="The replay budget was reached.")
        if number >= cfg["max_experiments"]:
            return decision("stop_attempt_cap", reason="The limit on Experiments was reached.")
        if idle:
            return decision("stop_idle", reason="The Loop waited more than 24 hours for a change.")
        return decision("needs_change", experiment=number + 1)
    if two_incomplete_in_a_row(runs):
        return decision("stop_incomplete", reason="Two Runs in a row could not be scored.")
    if state.get("budget_stop"):
        return decision("stop_budget", reason=state["budget_stop"])
    if charged >= dollars(cfg["budget_usd"]):
        return decision("stop_budget", reason="The replay budget was reached.")
    if not runs:
        # An Experiment that was proposed and has no Run yet gets its first Run.
        if experiment and experiment["number"] > 0:
            return decision("replay", experiment=experiment["number"])
        return decision("start_control", experiment=0)
    retry = runs[-1]["result"]["outcome"] == "incomplete"
    return decision("retry" if retry else "replay", experiment=experiment["number"])


def two_incomplete_in_a_row(runs: list[dict]) -> bool:
    """True when the last two Runs of an Experiment are collected and incomplete."""
    return len(runs) >= 2 and all((run["result"] or {}).get("outcome") == "incomplete" for run in runs[-2:])


def _validate_edit(cfg: dict, state: dict, override: dict, change: str, control_model: str | None) -> str | None:
    if not isinstance(change, str) or not change.strip():
        raise CandidateError("Start a candidate with one of a model or a system prompt and a change summary.")
    if not isinstance(override, dict) or set(override) not in ({"model"}, {"system_prompt"}):
        raise CandidateError("Start a candidate with one of a model or a system prompt and a change summary.")
    pinned = state["control_model"]
    if "model" in override:
        model = override["model"]
        if "model" not in cfg["allowed_changes"] or model not in cfg["allowed_models"]:
            raise CandidateError("The candidate model must be selected in the form.")
        pinned = pinned or control_model
        if not isinstance(pinned, str) or not pinned.strip():
            raise CandidateError("Resolve the inherited model and supply the control model before trying a model candidate.")
        if control_model and control_model != pinned:
            raise CandidateError("The inherited model is already pinned for this loop.")
    else:
        if control_model is not None:
            raise CandidateError("Supply the control model only with a model candidate.")
        if "system_prompt" not in cfg["allowed_changes"]:
            raise CandidateError("The form must enable system prompt changes.")
        prompt = override["system_prompt"]
        if not isinstance(prompt, str) or not prompt.strip():
            raise CandidateError("Provide a nonempty system prompt.")
    return pinned


def validate_candidate(cfg: dict, state: dict, override: dict, change: str, control_model: str | None) -> dict:
    """Validate a proposal for the current sparse-override submission path."""
    pinned = _validate_edit(cfg, state, override, change, control_model)
    if "model" in override and override["model"] == pinned:
        raise CandidateError("Choose a model that differs from the control.")
    if "system_prompt" in override and override["system_prompt"].strip() == (state["control_prompt"] or "").strip():
        raise CandidateError("Provide a nonempty system prompt that changes the control prompt.")
    if any(experiment["override"] == override for experiment in state["experiments"]):
        raise CandidateError("This override has already been tried. Choose a change based on the failed cases.")
    return {"override": override, "change": change.strip(), "control_model": pinned}


def resolve_candidate(
    cfg: dict, state: dict, edit: dict, change: str, control_model: str | None, *, base_experiment: int | None = None,
) -> dict:
    """Resolve one edit against the chosen base and reject previously tried pairs."""
    pinned = _validate_edit(cfg, state, edit, change, control_model)
    if state["control_prompt"] is None or pinned is None:
        raise CandidateError("Resolve the Control prompt and model before proposing an Experiment.")
    control = {"system_prompt": state["control_prompt"], "model": pinned}
    if base_experiment is None:
        base_number = experiment_base(cfg, state)
    elif base_experiment in eligible_bases(cfg, state):
        base_number = base_experiment
    else:
        raise CandidateError("Choose an earlier Experiment with all of its qualification Runs scored.")
    base = experiment_prompt_model(state, base_number, pinned)
    override = base | edit
    pair = _prompt_model_pair(override)
    if pair == _prompt_model_pair(control):
        raise CandidateError("This prompt and model match the Control Experiment.")
    if any(pair == _prompt_model_pair(control | experiment["override"]) for experiment in state["experiments"][1:]):
        raise CandidateError("This prompt and model have already been tried.")
    return {"base_experiment": base_number, "override": override, "change": change.strip(), "control_model": pinned}


def experiment_prompt_model(state: dict, number: int, control_model: str | None) -> dict:
    """Resolve the prompt and model of an Experiment against the recorded Control baseline."""
    control = {"system_prompt": state["control_prompt"], "model": control_model}
    return control if number == 0 else control | state["experiments"][number]["override"]


def _prompt_model_pair(override: dict) -> tuple[str | None, str | None]:
    prompt = override["system_prompt"]
    return (prompt.strip() if prompt is not None else None, override["model"])


def without_nulls(value):
    """Kitaru submission omits null object fields. Array elements keep their positions."""
    if isinstance(value, dict):
        return {key: without_nulls(item) for key, item in value.items() if item is not None}
    if isinstance(value, list):
        return [without_nulls(item) for item in value]
    return value


def matching_evaluations(specs: list[dict], evaluations: list[dict], result_ids: set[str]):
    """Use Kitaru's sorted JSON representation so booleans and numbers retain distinct identities."""
    expected = {}
    for spec in specs:
        params = without_nulls(spec.get("params", {}))
        expected[spec["version_id"], compact(params)] = spec | {"params": params}
    for row in evaluations:
        if row["session_id"] in result_ids:
            params = row.get("evaluator_params")
            key = row.get("evaluator_version_id"), compact({} if params is None else params)
            if (spec := expected.get(key)) is not None:
                yield row, spec


def evaluator_ref(spec: dict) -> str:
    """The `name@version` of an evaluator spec of the preflight. The evidence of a Run uses it as the key."""
    return f"{spec['evaluator']}@{spec['version']}"


def complete_runs(state: dict, number: int) -> list[dict]:
    """The complete Runs of one Experiment, in Run order."""
    if len(state["experiments"]) <= number:
        return []
    return [run for run in state["experiments"][number]["runs"]
            if run["result"] is not None and run["result"]["outcome"] != "incomplete"]


def eligible_bases(cfg: dict, state: dict) -> list[int]:
    """An Experiment can be a base once it has completed qualification."""
    numbers = [experiment["number"] for experiment in state["experiments"]]
    return [number for number in numbers if len(complete_runs(state, number)) >= cfg["n"]]


def proposal_evidence_run(state: dict) -> tuple[int, int] | None:
    """Use the latest Experiment with a scored Run and prefer its most recent failure."""
    for experiment in reversed(state["experiments"]):
        number = experiment["number"]
        runs = complete_runs(state, number)
        if runs:
            selected = next(
                (run for run in reversed(runs)
                 if any(session["result"] == "fail" for session in run_sessions(state, number, run["result"]))),
                runs[-1],
            )
            return number, selected["number"]
    return None


def complete_results(state: dict, number: int) -> list[dict]:
    """The results of the complete Runs of one Experiment. An incomplete Run decides nothing."""
    return [run["result"] for run in complete_runs(state, number)]


def control_results(state: dict) -> list[dict]:
    """The results of the complete Runs of the Control Experiment."""
    return complete_results(state, 0)


def run_sets(cfg: dict, state: dict, number: int) -> tuple[list[dict], list[dict]]:
    """The first n complete Runs of an Experiment, and the confirmation Runs: the n complete Runs after them.

    The order of the complete Runs decides the set of a Run, so no Run stores its set. An incomplete Run is
    in neither set, because it decides nothing.
    """
    results = complete_results(state, number)
    return results[:cfg["n"]], results[cfg["n"]:2 * cfg["n"]]


def experiment_state(cfg: dict, state: dict, number: int) -> str:
    """Where one Experiment is: `running`, `complete`, `incomplete`, `confirming`, `passed` or `not_passed`.

    `complete` is an Experiment with its first n complete Runs that does not get confirmation: the Control
    Experiment, or a mean below the target. A later Experiment whose first mean reaches the target is
    `confirming` until it has n confirmation Runs (ADR 0010 point 5). Then the mean of the confirmation Runs
    alone decides, because the first Runs chose the Experiment and must not also be the proof.
    `incomplete` is a later Experiment that two incomplete Runs in a row ended (ADR 0010 point 24), also
    during its confirmation. In the Control Experiment they end the Loop instead, so it is never `incomplete`.
    """
    first, confirmation = run_sets(cfg, state, number)
    ended = number > 0 and two_incomplete_in_a_row(state["experiments"][number]["runs"])
    if len(first) < cfg["n"]:
        return "incomplete" if ended else "running"
    if number == 0:
        return "complete"
    target = effective_target(cfg, state)
    require_perfect = "target" not in cfg and target == 1
    if not reaches(experiment_scores(state, number, cfg["k"], first)["mean"], target,
                   require_perfect=require_perfect):
        return "complete"
    if len(confirmation) < cfg["n"]:
        return "incomplete" if ended else "confirming"
    confirmed = reaches(experiment_scores(state, number, cfg["k"], confirmation)["mean"], target,
                        require_perfect=require_perfect)
    return "passed" if confirmed else "not_passed"


def _hundredths(value: Fraction) -> int:
    """Round to hundredths, half up, without a prior decimal conversion."""
    return (200 * value.numerator + value.denominator) // (2 * value.denominator)


def effective_target(cfg: dict, state: dict) -> Decimal | None:
    """Return the absolute Target or derive it from the first n complete Control Runs."""
    if "target" in cfg:
        return Decimal(cfg["target"])
    mean, _ = control_mean(cfg, state)
    if mean is None:
        return None
    control = Fraction(_hundredths(mean), 100)
    share = Fraction(cfg["improvement_over_control"])
    whole, cents = divmod(_hundredths(control + share * (1 - control)), 100)
    return Decimal(f"{whole}.{cents:02d}")


def reaches(mean: Fraction | None, target, *, require_perfect: bool = False) -> bool:
    """Compare at two decimals, or require an exact perfect score for a relative 100% Target."""
    if require_perfect:
        return mean == 1
    return mean is not None and target is not None and _hundredths(mean) >= _hundredths(Fraction(target))


def pass_k(passes: int, runs: int, k: int) -> Fraction:
    """The pass^k of one session with `passes` passes in `runs` Runs, as tau-bench defines it."""
    return Fraction(comb(passes, k), comb(runs, k))


def session_passes(state: dict, number: int, results: list[dict] | None = None) -> dict[str, int | None]:
    """The passes of each session in the complete Runs of one Experiment, in cohort order.

    `results` limits the count to one set of Runs (see `run_sets`). Without it, each complete Run counts.

    The Control Experiment decides where an evaluator applies, and a session passes in a Run when each
    evaluator that applies to it gives a pass. A session to which no evaluator applies gets None: it is
    neither passed nor failed. The order is the order of the cohort, which the preflight records in
    `member_order` (a Loop started before it falls back to the keys of `members`).
    """
    if results is None:
        results = complete_results(state, number)
    applies = applying_to_cohort(state, control_results(state))
    passes = {}
    for session in state["preflight"].get("member_order") or list(applies):
        refs = applies[session]
        passes[session] = sum(
            all((result["verdicts"].get(session) or {}).get(ref) is True for ref in refs) for result in results
        ) if refs else None
    return passes


def experiment_scores(state: dict, number: int, k: int, results: list[dict] | None = None) -> dict:
    """The mean pass^k of one Experiment and the group of each session (ADR 0010 points 1 and 26).

    The caller gives an Experiment with at least k complete Runs, because a pass^k needs them. A session
    to which no evaluator applies is not in the mean and has no group. The mean stays exact for ranking
    and reporting; only `reaches` rounds it for target comparisons. It is None when no session counts.
    `results` limits the numbers to one set of Runs (see `run_sets`). Without it, each complete Run counts.
    """
    if results is None:
        results = complete_results(state, number)
    runs = len(results)
    sessions, scores = {}, []
    for session, passes in session_passes(state, number, results).items():
        if passes is None:
            sessions[session] = {"group": None}
            continue
        group = "consistent_pass" if passes == runs else "consistent_fail" if passes == 0 else "inconsistent"
        sessions[session] = {"group": group}
        scores.append(pass_k(passes, runs, k))
    return {"mean": sum(scores, Fraction(0)) / len(scores) if scores else None, "sessions": sessions}


def experiment_base(cfg: dict, state: dict) -> int:
    """Return the base Experiment number according to ADR 0010 point 27."""
    control = complete_results(state, 0)
    if len(control) < cfg["n"]:
        return 0
    best_mean = experiment_scores(state, 0, cfg["k"], control)["mean"]
    if best_mean is None:
        return 0
    best_number = 0
    for experiment in state["experiments"][1:]:
        number = experiment["number"]
        results = complete_results(state, number)
        if len(results) >= cfg["n"]:
            mean = experiment_scores(state, number, cfg["k"], results)["mean"]
            if mean is not None and mean > best_mean:
                best_number, best_mean = number, mean
    return best_number


def experiment_report(cfg: dict, state: dict, number: int) -> dict:
    """The numbers of one Experiment that the API shows: its means and each session (ADR 0010 points 26, 28).

    The passes of a session show while the Experiment runs. Its pass^k, its group and the mean of the
    Experiment wait for the n complete Runs, because only those decide, and they are None before. A
    session to which no evaluator applies has `counts` false and no passes. The sessions and `mean` come
    from the first n complete Runs only. `confirmation_mean` is the mean of the n confirmation Runs alone,
    and it is None until they are all complete, so the two numbers stay apart.

    `worse_sessions` are the sessions that passed in fewer of the first n Runs than in the n Runs of the
    Control Experiment. Both have n Runs, so the passes compare directly. It is None until the Experiment
    has its n Runs. The cost of each session stands next to its cost in the Control Experiment, and it
    decides nothing (point 29).
    """
    first, confirmation = run_sets(cfg, state, number)
    runs = len(first)
    scores = experiment_scores(state, number, cfg["k"], first) if runs >= cfg["n"] else None
    confirmed = (experiment_scores(state, number, cfg["k"], confirmation)["mean"]
                 if len(confirmation) >= cfg["n"] else None)
    control = session_passes(state, 0, run_sets(cfg, state, 0)[0])
    costs, control_costs = session_costs(state, number), session_costs(state, 0)
    sessions, worse = [], []
    for session, passes in session_passes(state, number, first).items():
        counted = passes is not None
        score = pass_k(passes, runs, cfg["k"]) if scores and counted else None
        if scores and counted and passes < control[session]:
            worse.append(session)
        sessions.append({
            "session_id": session, "counts": counted, "passes": passes, "runs": runs,
            "pass_k": mean_text(score) if score is not None else None,
            "group": scores["sessions"][session]["group"] if scores else None,
            "cost_usd": str(costs[session][0]), "cost_runs": costs[session][1],
            "control_cost_usd": str(control_costs[session][0]), "control_cost_runs": control_costs[session][1],
        })
    mean = scores["mean"] if scores else None
    return {"mean": actual_mean_text(mean) if mean is not None else None,
            "confirmation_mean": actual_mean_text(confirmed) if confirmed is not None else None, "sessions": sessions,
            "worse_sessions": worse if scores else None}


def counted_evaluators(state: dict, number: int, result: dict) -> dict[str, set[str]]:
    """For each session of the cohort, the evaluators whose result counts in one collected Run of Experiment
    `number`: those that the Control Experiment decided apply, less those with an N/A in that Run when it is a
    Run of the Control Experiment. It reads the Control Runs collected until now, so a later N/A in the Control
    Experiment also stops a result from counting in an earlier Run."""
    applies = applying_to_cohort(state, control_results(state))
    n_a = result.get("n_a") or {}
    return {session: refs - (set(n_a.get(session, [])) if number == 0 else set()) for session, refs in applies.items()}


def run_sessions(state: dict, number: int, result: dict) -> list[dict]:
    """The result of each session in one collected Run of Experiment `number`, in cohort order.

    It follows the rules of `session_passes`, so each result agrees with the passes, the groups and the mean:
    an evaluation counts as `counted_evaluators` says. A session is `unscored` when the Run could not score it,
    `not_counted` when no evaluation counts, and else `pass` when each evaluation that counts is a pass, or
    `fail`.
    """
    counted = counted_evaluators(state, number, result)
    verdicts, n_a = result.get("verdicts") or {}, result.get("n_a") or {}
    unscored, costs = set(result.get("unscored_session_ids") or []), result.get("costs") or {}
    sessions = []
    for session in state["preflight"].get("member_order") or list(counted):
        listed = set(n_a.get(session, []))
        evaluations = {ref: {"passed": passed, "n_a": ref in listed, "counts": ref in counted[session]}
                       for ref, passed in (verdicts.get(session) or {}).items()}
        counting = [item["passed"] for item in evaluations.values() if item["counts"]]
        if session in unscored or session not in verdicts:
            session_result = "unscored"
        elif not counting:
            session_result = "not_counted"
        else:
            session_result = "pass" if all(passed is True for passed in counting) else "fail"
        sessions.append({"session_id": session, "result": session_result, "cost_usd": costs.get(session),
                         "evaluations": evaluations})
    return sessions


def provisional_sessions(state: dict, run: dict, replays: list[dict], evaluations: list[dict],
                         sessions: dict[str, dict]) -> list[dict]:
    """The Provisional result of each session that the open Run has scored, in cohort order (ADR 0014).

    `run`, `replays`, `evaluations` and `sessions` are what Kitaru has now for the run, which is the last
    Run of the last Experiment of `state`. A session is in the list only when the collect of the Run would
    score it with that, so `score_run` and `run_sessions` decide here as they do for a collected Run: the
    rules for an N/A and for a result that counts are not written a second time. The cost sums of
    `score_run` are not used, because a Provisional result decides nothing.
    """
    number = state["experiments"][-1]["number"]
    scored = run_sessions(state, number, score_run(state, run, replays, evaluations, sessions))
    return [{"session_id": session["session_id"], "result": session["result"], "evaluations": session["evaluations"]}
            for session in scored if session["result"] != "unscored"]


def decided_run(state: dict, number: int, run: dict) -> dict:
    """One collected Run of Experiment `number` as the Control Experiment decides it now: one decision for each
    session of the cohort (`run_sessions`) gives the result of each session, the counts `passed`, `failed`
    and `unscored`, and each row of the evidence, if the Run has them.

    `score_run` stores the counts and the rows when it collects the Run. A Run of the Control Experiment is
    scored with only the Control Runs before it, so an N/A in a later Control Run can change what counts in
    it. Each answer shows the Run through this function, so the counts, the failed cases and the result of
    each session agree. A row keeps its evaluations: a session with two replays has two rows, and neither
    passes or fails, because the session is `unscored`.
    """
    if (result := run.get("result")) is None:
        return run
    sessions = run_sessions(state, number, result)
    results = [session["result"] for session in sessions]
    decided = run | {"result": result | {
        "kitaru_cost_usd": result.get("kitaru_cost_usd", result["recorded_cost_usd"]),
        "repriced_cost_usd": result.get("repriced_cost_usd", "0"),
        "cost_usd": run_cost(result),
        "sessions": sessions, "passed": results.count("pass"), "failed": results.count("fail"),
        "unscored": results.count("unscored"),
    }}
    if run.get("evidence") is not None:
        decision = {session["session_id"]: session["result"] for session in sessions}
        counted = counted_evaluators(state, number, result)
        decided["evidence"] = [
            _decided_row(row, decision.get(row["baseline_session_id"]), counted.get(row["baseline_session_id"], set()))
            for row in run["evidence"]
        ]
    return decided


def _decided_row(row: dict, session_result: str | None, counted: set[str]) -> dict:
    """One row of evidence with the decision for its session: it passes or fails only with its session, and
    each evaluation says whether it counts."""
    return row | {
        "passed": {"pass": True, "fail": False}.get(session_result), "counts": bool(counted),
        "evaluations": {ref: item | {"counts": ref in counted} for ref, item in row["evaluations"].items()},
    }


def session_costs(state: dict, number: int) -> dict[str, tuple[Decimal, int]]:
    """For each session of the cohort, its recorded cost added up over the collected Runs of one Experiment,
    and the number of those Runs that recorded a cost for it. An incomplete Run counts, because it was spent."""
    costs = {session: (Decimal(0), 0) for session in state["preflight"]["members"]}
    if len(state["experiments"]) > number:
        for run in state["experiments"][number]["runs"]:
            for session, cost in ((run["result"] or {}).get("costs") or {}).items():
                if cost is not None and session in costs:
                    total, runs = costs[session]
                    costs[session] = (total + dollars(cost), runs + 1)
    return costs


def control_mean(cfg: dict, state: dict) -> tuple[Fraction | None, int]:
    """The mean of the Control Experiment over its n Runs, and those Runs. The mean is None before the n Runs,
    and when no session counts."""
    first = run_sets(cfg, state, 0)[0]
    return (experiment_scores(state, 0, cfg["k"], first)["mean"] if len(first) >= cfg["n"] else None), len(first)


def has_n_runs(cfg: dict, state: dict, number: int) -> bool:
    return len(run_sets(cfg, state, number)[0]) >= cfg["n"]


def best_experiment(cfg: dict, state: dict) -> dict | None:
    """The best Experiment so far (ADR 0010 point 27), with its mean and the mean of the Control Experiment,
    or None. It is the base of the next Experiment (`experiment_base`), so the two cannot disagree; the
    Control Experiment as the base means that no Experiment is the best."""
    number = experiment_base(cfg, state)
    if number == 0:
        return None
    best = state["experiments"][number]
    results = complete_results(state, number)
    control, control_runs = control_mean(cfg, state)
    return {"experiment": number, "experiment_id": best["experiment_id"], "override": best["override"],
            "change": best["change"], "mean": actual_mean_text(experiment_scores(state, number, cfg["k"], results)["mean"]),
            "runs": len(results), "control_mean": actual_mean_text(control), "control_runs": control_runs}


def named_best_experiment(cfg: dict, state: dict, outcome: str | None) -> dict:
    """What a Loop says about its best Experiment, for its outcome (ADR 0010 point 28). None is a running Loop.

    A running Loop and a Loop that a limit ended (`budget_reached`, `max_experiments`) name the best
    Experiment. A Loop that passed names its winner instead, and a Loop that did not finish (`error`,
    `stopped_by_user`, `stopped_idle`) must not point at an Experiment. `no_experiment_did_better` says that
    the Loop could name one, and that a later Experiment with its n Runs was compared with the Control
    Experiment and none did better. Before such a comparison there is nothing to say.
    """
    if outcome not in (None, "budget_reached", "max_experiments"):
        return {"best_experiment": None, "no_experiment_did_better": False}
    best = best_experiment(cfg, state)
    compared = control_mean(cfg, state)[0] is not None and any(
        has_n_runs(cfg, state, experiment["number"]) for experiment in state["experiments"][1:])
    return {"best_experiment": best, "no_experiment_did_better": best is None and compared}


def mean_text(mean: Fraction) -> str:
    """A pass^k or a mean pass^k as a person reads it: four decimal places."""
    return str((Decimal(mean.numerator) / Decimal(mean.denominator)).quantize(Decimal("0.0001"), ROUND_HALF_EVEN))


def actual_mean_text(mean: Fraction) -> str:
    """Report the calculated mean without the target comparison's rounding.

    At least four decimal places preserve the existing representation of short values. Longer values
    keep decimal precision, so reporting cannot turn 0.79996 into its comparison value of 0.80.
    """
    with localcontext() as context:
        context.prec = max(28, len(str(mean.numerator)), len(str(mean.denominator)))
        value = Decimal(mean.numerator) / Decimal(mean.denominator)
        return format(value, ".4f") if value.as_tuple().exponent > -4 else str(value)


def applying(members, refs: list[str], results: list[dict]) -> dict[str, set[str]]:
    """For each session of the cohort, the evaluators that apply to it (ADR 0010 point 10).

    `results` are the results of the complete Runs of the Control Experiment. An evaluator applies to a
    session when it gave a verdict for that session in each of them, so one N/A is sufficient to stop
    its results for that session from counting for the rest of the Loop.
    """
    n_a = {(session, ref) for result in results for session, listed in (result.get("n_a") or {}).items()
           for ref in listed}
    return {session: {ref for ref in refs if (session, ref) not in n_a} for session in members}


def applying_to_cohort(state: dict, results: list[dict]) -> dict[str, set[str]]:
    """`applying` for the cohort and the evaluators of the Loop. It reads the preflight, which the
    stored Loop and `rules_state` both have, because the routes decide on the stored Loop."""
    checked = state["preflight"]
    return applying(checked["members"], [evaluator_ref(spec) for spec in checked["evaluator_specs"]], results)


def unused_evaluators(state: dict) -> list[dict]:
    """Each evaluator that applies to no session, with its reason (ADR 0010 point 13, SC-639).

    `state` holds the Run just collected. Only the complete Runs of the Control Experiment decide, and a
    later Run can only take more sessions away from an evaluator, so the list can only grow and is never
    wrong. The collect of each Control Run records it, so a Loop that ends in the Control Experiment, for
    any reason, still reports it. It is empty after the Control Experiment and before its first complete
    Run. Whether the evaluators also leave the settings of the Loop is a separate choice of the caller
    (`leaves_settings`).
    """
    if state["experiments"][-1]["number"] != 0:
        return []
    results = control_results(state)
    applies = applying_to_cohort(state, results)
    return [
        {"evaluator": ref, "reason": EVALUATOR_APPLIES_TO_NO_SESSION}
        for ref in (evaluator_ref(spec) for spec in state["preflight"]["evaluator_specs"])
        if not any(ref in refs for refs in applies.values())
    ]


def leaves_settings(next_action: str) -> bool:
    """True when the unused evaluators leave the settings of the Loop with the Run just collected.

    That is when the Loop goes on to a change, so they do not run in
    later Runs. A Loop that ends keeps its settings: no later Run comes, and an empty list of evaluators
    would not be valid settings. It still reports them (`unused_evaluators`).
    """
    return next_action == "needs_change"


def evaluation(results: list[dict]) -> dict:
    """The evaluation of one evaluator for one session, from each of its results (ADR 0010 point 12).

    An evaluator can write several named results for one session. Each result with a verdict must be a
    pass, and a result with no verdict is ignored. With no verdict at all, the evaluation is an N/A. The
    evaluation shows the first result that fails, or the first result with a verdict, so its explanation
    is the one that decided.
    """
    verdicts = [row for row in results if type(row.get("passed")) is bool]
    failed = [row for row in verdicts if row["passed"] is False]
    shown = (failed or verdicts or results or [{}])[0]
    return {
        "id": shown.get("id"), "passed": not failed if verdicts else None, "explanation": shown.get("explanation"),
        "n_a": bool(results) and not verdicts,
    }


def missing_evaluation_reason(missing: list[tuple[str, str]]) -> str:
    """The `run_error` of a Run in which an evaluator has no result for a session (ADR 0010 point 14).

    `missing` holds (session, evaluator) pairs. The text names the first pair, so the Loop owner knows
    where to look, and counts the others.
    """
    session_name, ref = missing[0]
    text = f"The evaluation of `{ref}` for the session `{session_name}` is missing after an error"
    if more := len(missing) - 1:
        text += f", and {more} more evaluation{'s are' if more > 1 else ' is'} missing"
    return text + "."


def score_run(state: dict, run: dict, replays: list[dict], evaluations: list[dict], sessions: dict[str, dict],
              filled_costs: dict[str, SessionCost] | None = None, *, judge_recorded: Decimal = Decimal(0),
              judge_estimate: Decimal = Decimal(0),
              unknown_judges: list[str] | None = None, judge_evaluated: list[str] | None = None) -> dict:
    """Score one finished run from what Kitaru returned for it.

    `replays` and `evaluations` are the run's rows and `sessions` maps each result session id to its
    session. `filled_costs` carries the known model spend for sessions whose cost Kitaru left null.
    The run is the last Run of the last Experiment of `state`.

    Only the result of an evaluator that applies to a session counts (`applying`). In a Run of the
    Control Experiment, an N/A also stops the result from counting in that Run. In a later Run, an N/A
    from an evaluator that applies is a fail. A session passes when each result that counts is a pass. A
    session with no result that counts is neither passed nor failed. A Run has no colour (ADR 0010 point
    8): it is `complete`, and `passed` of `passed` + `failed` sessions passed, or it is `incomplete` when
    it cannot be fully scored, also when an evaluator has no result for a session: a missing result is not
    an N/A.

    `verdicts` keeps the verdict of each evaluator for each session (None for an N/A or a missing result)
    in the result of the Run. The rows go to the evidence, which a decision does not read, and the mean
    pass^k needs the verdicts again once the Control Experiment has decided where each evaluator applies.
    """
    result_ids = {r["result_session_id"] for r in replays if r.get("result_session_id")}
    refs = {spec["version_id"]: evaluator_ref(spec) for spec in state["evaluators"]}
    results_by_session = {}
    for row, spec in matching_evaluations(state["evaluators"], evaluations, result_ids):
        results_by_session.setdefault(row["session_id"], {}).setdefault(spec["version_id"], []).append(row)

    in_control = state["experiments"][-1]["number"] == 0
    applies = applying(state["members"], list(refs.values()), control_results(state))
    sessions = {session_id: sessions[session_id] for session_id in result_ids if session_id in sessions}
    filled_costs = filled_costs or {}
    rows, n_a, missing, unscored_ids = [], {}, [], set()
    for replay in replays:
        baseline_id = replay["baseline_session_id"]
        result_id = replay.get("result_session_id")
        session = sessions.get(result_id, {})
        found = results_by_session.get(result_id, {})
        session_evaluations = {ref: evaluation(found.get(evaluator_id, [])) for evaluator_id, ref in refs.items()}
        if listed := sorted(ref for ref, item in session_evaluations.items() if item["n_a"]):
            n_a[baseline_id] = listed
        counted = applies.get(baseline_id, set()) - (set(listed) if in_control else set())
        for ref, item in session_evaluations.items():
            item["counts"] = ref in counted
        session_name = state["members"].get(baseline_id, baseline_id)
        if session.get("status") == "completed" and not session.get("error"):
            # The agent answered, so an evaluator with no result failed on it: an error, not an N/A.
            missing += [(session_name, ref) for evaluator_id, ref in refs.items() if not found.get(evaluator_id)]
        complete = (
            replay["status"] == "completed" and session.get("status") == "completed" and not session.get("error")
            and all(found.get(evaluator_id) for evaluator_id in refs)
        )
        if not complete:
            unscored_ids.add(baseline_id)
        session_cost = session.get("cost")
        if session_cost is None and (filled := filled_costs.get(result_id)) is not None:
            if (total := filled.total) is not None:
                session_cost = str(total)
        rows.append({
            "case": session_name, "baseline_session_id": baseline_id,
            "replay_id": replay["id"], "replay_status": replay["status"], "result_session_id": result_id,
            "result_status": session.get("status"), "error": replay.get("error") or session.get("error"),
            "passed": all(session_evaluations[ref]["passed"] is True for ref in counted) if complete and counted else None,
            "counts": bool(counted),
            "evaluations": session_evaluations, "input": session.get("inputs"),
            "reply": session.get("outputs"), "cost_usd": session_cost,
        })
    seen = {row["baseline_session_id"] for row in rows}
    # A session with two replays in one Run has no one result in it.
    unscored_ids |= {session for session in seen if sum(row["baseline_session_id"] == session for row in rows) > 1}
    expected_members = state["members"].keys()
    valid = (
        run["status"] == "completed" and seen == expected_members and len(rows) == len(expected_members)
        and len(result_ids) == len(expected_members) and not unscored_ids
    )
    scored_rows = [row for row in rows if row["baseline_session_id"] not in unscored_ids]
    kitaru_cost = repriced_cost = Decimal(0)
    cost_incomplete = len(sessions) != len(expected_members) or sessions.keys() != result_ids
    for session_id, session in sessions.items():
        if session.get("cost") is not None:
            kitaru_cost += dollars(session["cost"])
        elif (filled := filled_costs.get(session_id)) is not None:
            kitaru_cost += filled.kitaru
            repriced_cost += filled.repriced
            cost_incomplete |= not filled.complete
        else:
            cost_incomplete = True
    recorded = kitaru_cost + repriced_cost + judge_recorded
    # A session of the cohort can have several replays, each with its own result session, and each was spent.
    spent: dict[str, dict[str, Decimal]] = {}
    for row in rows:
        by_result = spent.setdefault(row["baseline_session_id"], {})
        if row["result_session_id"] and row["cost_usd"] is not None:
            by_result[row["result_session_id"]] = dollars(row["cost_usd"])
    return {
        "run_id": run["id"], "run_status": run["status"],
        "run_error": run.get("error") or (missing_evaluation_reason(missing) if missing else None),
        "outcome": "complete" if valid else "incomplete",
        "passed": sum(row["passed"] is True for row in scored_rows),
        "failed": sum(row["passed"] is False for row in scored_rows),
        "unscored": len(unscored_ids | (expected_members - seen)),
        "missing_session_ids": sorted(expected_members - seen),
        "unscored_session_ids": sorted(unscored_ids | (expected_members - seen)),
        "n_a": n_a,
        "verdicts": {row["baseline_session_id"]: {ref: item["passed"] for ref, item in row["evaluations"].items()}
                     for row in rows},
        "costs": {session: str(sum(by_result.values(), Decimal(0))) if by_result else None
                  for session, by_result in spent.items()},
        "kitaru_cost_usd": str(kitaru_cost), "repriced_cost_usd": str(repriced_cost),
        "recorded_cost_usd": str(recorded), "cost_usd": str(recorded + judge_estimate),
        "judge_recorded_usd": str(judge_recorded), "judge_estimate_usd": str(judge_estimate), "judge_cost_unknown": unknown_judges or [],
        "judge_evaluated": judge_evaluated or [],
        "cost_incomplete": cost_incomplete,
        "rows": rows,
    }


def plan_submission(cfg: dict, state: dict, step: dict, estimate: Decimal) -> dict:
    """Return {"estimate": ...} when the next replay fits the budget, else {"budget_stop": reason}."""
    if dollars(step["accounted_cost_usd"]) + estimate > dollars(cfg["budget_usd"]):
        return {"budget_stop": f"The next replay was estimated at ${estimate} and would exceed the budget."}
    return {"estimate": estimate}


def description(cfg: dict, experiment: dict) -> str:
    """The Kitaru experiment description for one Experiment: one line with its number, its change and the
    hypothesis of the Loop. The experiment list of the dashboard shows the change from this line. The line
    keeps the old word `Round`, because the dashboard reads the line of a Skill Loop and of a backend Loop
    with one parser (`lapSummary`), and that parser removes `Round <number>:`. The numbers and the result
    of a Loop are in the API of the backend (sc-617), so no line of settings or of the result is written
    here."""
    change = " ".join(experiment["change"].splitlines())
    if cfg.get("hypothesis"):
        change += " Hypothesis: " + " ".join(cfg["hypothesis"].splitlines())
    return f"Round {experiment['number']}: {change}"


def end_state(stop: str, experiment: int | None = None) -> dict:
    """The `status` and `outcome` for the end of a Loop.

    `stop` is a key of END_STATES or `stop_success`. A pass needs the number of the Experiment that
    passed: a pass of the Control Experiment (0) is `already_passing`, any other pass is `passed`.
    """
    if stop == "stop_success":
        if experiment is None:
            raise ValueError("A pass needs the number of the Experiment that passed.")
        return {"status": "completed", "outcome": "already_passing" if experiment == 0 else "passed"}
    if stop not in END_STATES:
        raise ValueError(f"Not the end of a Loop: {stop!r}")
    status, outcome = END_STATES[stop]
    return {"status": status, "outcome": outcome}


# sc-578: a live worker outside the Loop that can take its tasks. Kitaru 0.27.6 combines the claims of a
# worker with OR, keeps a worker with a job scope to the tasks of that job, and gives the agent tasks of
# each version to an `agent` claim with no version. A worker scope is a filter, not a lock (sc-383), so
# the warning cannot prevent the claim. Selectors are not read: a warning for a worker that cannot
# claim is accepted. The workers of a Loop task have a job scope, so no Loop is warned about another.
FOREIGN_WORKER = (
    "A worker that does not belong to this Loop is live and can take its tasks: `{name}` "
    "(claims: {claims}; platform: {platform}). A Run that it takes part in is incomplete. "
    "Stop it, or start it with `--claim importer --claim analyzer`."
)


def can_take_loop_tasks(worker: dict, agent_version_id: str) -> bool:
    if worker.get("live") is False:
        return False
    scope = worker.get("scope") or {}
    if scope.get("job_id"):
        return False
    claims = scope.get("claims") or []
    if not claims:
        return True
    return any(
        claim.get("kind") == "evaluator"
        or (claim.get("kind") == "agent" and claim.get("agent_version_id") in (None, agent_version_id))
        for claim in claims
    )


def foreign_workers(workers: list[dict], agent_version_id: str) -> list[dict]:
    """The workers, in the order of the list, that are live, have no job scope, and can claim a task
    of a Loop on `agent_version_id`. The account of a worker does not matter."""
    return [worker for worker in workers if can_take_loop_tasks(worker, agent_version_id)]


def _claim_text(claim: dict) -> str:
    kind = str(claim.get("kind"))
    version = claim.get("agent_version_id")
    return f"{kind} for agent version {version}" if version else kind


def judge_cost_warnings(refs: set[str] | list[str]) -> list[str]:
    return [
        f"Judge cost is not included for evaluator {ref}: its model or price is unknown. "
        "To include it, set `judge_models` or `judge_estimate_usd` when you start the next Loop."
        for ref in sorted(refs)
    ]


def worker_warnings(workers: list[dict], agent_version_id: str) -> list[str]:
    """One warning for each worker of `foreign_workers`, with its name, claims and platform."""
    warnings = []
    for worker in foreign_workers(workers, agent_version_id):
        claims = list(dict.fromkeys(_claim_text(c) for c in (worker.get("scope") or {}).get("claims") or []))
        warnings.append(FOREIGN_WORKER.format(
            name=worker.get("name") or worker.get("id"),
            claims=", ".join(claims) or "none",
            platform=(worker.get("runtime") or {}).get("platform") or "unknown",
        ))
    return warnings
