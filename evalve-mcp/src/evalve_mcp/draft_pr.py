"""This module writes the instruction for the draft PR of a passed Loop, because the MCP makes no GitHub call and
runs no `git` or `gh`. The coding agent does the work and reports the result with `evalve_loop_record_draft_pr`.
"""

from evalve_mcp.loop_text import rigor_text, target_text

STEPS = """\
Do these steps in this order.
1. Work in the checkout of the agent repo. Do not change the Teammate's current branch or uncommitted work. For example, use `git worktree`.
2. Make sure that the commit `{source_commit}` is in the checkout. Fetch it if it is not.
3. Look for an existing PR from the branch `{branch}`, in each state. If one exists, check that it is a draft and that its branch has one commit on top of `{source_commit}`. Then report it with state `opened`. Do not make a second PR.
4. Choose the target branch of the PR: the default branch of the repo if it contains `{source_commit}`. If not, the one remote branch that contains it. If several branches contain it, or none, ask the Teammate.
5. If the Winner has no prompt change, make no PR and report `not_created` with that reason.
6. Make the branch `{branch}` at `{source_commit}`. Change the code or the text file so that the agent's system prompt is the winning prompt. Make one commit.
7. Push with no force. If the branch exists on the remote, use it only if it holds exactly the one expected commit. If not, report `failed` with the reason.
8. Open the PR with `gh pr create --draft`, with the title and the body below.
9. Report the result with `evalve_loop_record_draft_pr`: `opened` with `branch`, `commit` (the commit of the branch head) and `url` (the PR URL); `not_created` with a `reason` when no PR must be made; `failed` with a `reason` for an error that a later try can pass (network, login, push refused)."""

RETRY = (
    "Your last try was reported as `failed` with this reason: {reason}\n"
    "If the reason is a problem that you cannot fix yourself (for example, you are not logged in to GitHub), "
    "tell the Teammate and stop. Do not try again until it is fixed."
)

PROMPT_AND_MODEL = (
    "The Winner changed the prompt and the model (`{model}`). The PR changes the prompt only. "
    "The PR body must name the model, so that the reviewer can change it by hand."
)
NO_PROMPT_CHANGE = (
    "The Winner has no prompt change{model}. Step 5 applies to this Loop: when step 3 finds no existing PR, make no PR "
    "and report `not_created` with the reason that the Winner has no prompt change."
)


def wants_draft_pr(status: dict) -> bool:
    """Whether the instruction applies to this Loop status. The check of the caller is not part of it."""
    record = status.get("draft_pr")
    return (
        status.get("status") == "completed"
        and status.get("outcome") == "passed"
        and (status.get("setup") or {}).get("draft_pr") is True
        and (record is None or (isinstance(record, dict) and record.get("state") == "failed"))
        and isinstance(status.get("winner"), dict)
        and bool(status.get("source_commit"))
    )


def draft_pr_instruction(status: dict) -> str:
    loop_id = status["loop_id"]
    branch = f"evalve-loop-{loop_id}"
    source_commit = status["source_commit"]
    setup = status["setup"]
    winner = status["winner"]
    experiments = status.get("experiments") or []
    control = experiments[0] if experiments else {}
    agent_name = status.get("agent_name") or status["agent_id"]
    override = winner.get("override") or {}
    model = override.get("model")
    prompt_changed = _changed(status, "system_prompt", _control_prompt(setup, control))
    model_changed = _changed(status, "model", setup.get("control_model"))

    parts = ["DRAFT PR INSTRUCTION", _intro(loop_id)]
    record = status.get("draft_pr")
    if record:
        parts.append(RETRY.format(reason=record.get("reason") or "none given"))
    parts.append(STEPS.format(branch=branch, source_commit=source_commit))

    if prompt_changed:
        if model_changed:
            parts.append(PROMPT_AND_MODEL.format(model=model))
    else:
        parts.append(NO_PROMPT_CHANGE.format(model=f" (it changed the model to `{model}`)" if model_changed else ""))

    parts.append(_prompt("CONTROL PROMPT", _control_prompt(setup, control)))
    if prompt_changed:
        parts.append(_prompt("WINNING PROMPT", override["system_prompt"]))

    title = f"Evalve Loop: {agent_name}, {loop_id}"
    parts.append(f"PR title:\n{title}")
    parts.append("PR body (fill the values as written; you write only the two parts marked WRITE):\n"
                 + _body(status, setup, winner, experiments, control, agent_name, model if model_changed else None, prompt_changed))
    return "\n\n".join(parts)


def _changed(status: dict, field: str, control_value: str | None) -> bool:
    """Whether the Winner changed `system_prompt` or `model` from the Control.

    The override of a Winner holds the full prompt and model pair, with the Control value in the field that
    no edit changed, so the key alone says nothing. The edits along the chain of base Experiments say what was
    changed. An Experiment from before the edits were recorded has a sparse override, where the key is the change.
    """
    winner = status["winner"]
    value = (winner.get("override") or {}).get(field)
    if value is None:
        return False
    by_number = {item["number"]: item for item in status.get("experiments") or []}
    number, seen, changed = winner["experiment"], set(), None
    while number not in (None, 0) and number in by_number and number not in seen:
        seen.add(number)
        experiment = by_number[number]
        edit = experiment.get("proposed_edit")
        if edit is None:
            changed = True
            break
        changed = changed or field in edit or (
            field == "system_prompt" and experiment.get("proposed_system_prompt_omitted") is True
        )
        number = experiment.get("base_experiment")
    if changed is None:
        changed = True
    # An edit can put the Control value back. The Control value is not always in the status.
    return changed and (control_value is None or value.strip() != control_value.strip())


def _intro(loop_id: str) -> str:
    return (
        f"The Teammate asked for a draft PR when Loop {loop_id} passed. You make it with `git` and `gh`; Evalve makes "
        "no call to GitHub. This reply has these instructions only while no PR is recorded for the Loop."
    )


def _control_prompt(setup: dict, control: dict) -> str | None:
    return setup.get("control_prompt") or (control.get("override") or {}).get("system_prompt")


def _prompt(label: str, prompt: str | None) -> str:
    if prompt is None:
        return (
            f"{label}: not given in the Loop. Find the current system prompt of the agent in its code, "
            "and use it as the Control prompt."
        )
    return f"{label} (in full):\n-----BEGIN {label}-----\n{prompt}\n-----END {label}-----"


def _agent_version_id(setup: dict, control: dict) -> str:
    """The exact id that the Control Runs used. `setup.agent_version` is only the reference that the Teammate gave."""
    for run in control.get("runs") or []:
        if run.get("agent_version_id"):
            return run["agent_version_id"]
    return setup.get("agent_version") or "not recorded in the Loop status"


def _body(status, setup, winner, experiments, control, agent_name, model, prompt_changed) -> str:
    sessions = [row["session_id"] for row in control.get("sessions") or []]
    evaluators = [item["ref"] for item in setup.get("evaluators") or []]
    rigor = rigor_text(setup)
    lines = [
        f"**Loop:** {setup['name']} ({status['loop_id']})",
        f"**Agent:** {agent_name} (id {status['agent_id']}), agent version id {_agent_version_id(setup, control)}, "
        f"built commit {status['source_commit']}",
        f"**Cohort:** cohort version id {setup['cohort_version_id']}, {len(sessions)} sessions. "
        "Put the session ids in a collapsed `<details>` list:",
        "  " + ", ".join(sessions),
        "**Evaluators:** " + (", ".join(evaluators) or "none"),
        f"**Result:** Winner is Experiment {winner['experiment']}. Mean pass^k: Control Experiment "
        f"{control.get('mean')}, Winner {winner.get('mean')}. "
        f"{target_text(status) or 'Target: not recorded in the Loop status'}."
        + (f" {rigor}." if rigor else "")
        + (f" The Winner also changed the model to `{model}`; this PR does not." if model and prompt_changed else ""),
        "**Prompt change:** WRITE a short summary of the change from the Control prompt to the winning prompt.",
        "**Loop narrative:** these lines, then WRITE a few sentences about how the Loop went:",
    ]
    lines += [
        f"  - Experiment {item['number']}: {item.get('change') or 'Control'}, mean pass^k {item.get('mean')}"
        for item in experiments
    ]
    return "\n".join(lines)
