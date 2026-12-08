# Handoff path check: a coding agent runs an approved setup and asks nothing

> **Version scope: backend and Evalve MCP 0.10.0 and later.** The story is
> [sc-711](https://app.shortcut.com/team-4-1/story/711). Cases 1, 10 and 11 check the model list behavior from
> [sc-715](https://app.shortcut.com/team-4-1/story/715) using a hand-written Handoff. The live check with a
> dashboard-generated Handoff is part of [sc-721](https://app.shortcut.com/team-4-1/story/721).

This runbook is for a person. It checks that a coding agent with the Evalve MCP runs a New Loop handoff prompt to its Outcome with no question, and that it starts nothing when it cannot use the approved setup. The handoff prompt is in this file as a template, so the check does not need the New Loop page.

The automated tests of `evalve-mcp` check the text of the tool descriptions and the recovery text. This runbook checks what a coding agent does with that text.

| Case | What it shows | A Loop starts |
|---|---|---|
| 1 | A valid prompt-only setup runs to its Outcome with no question | Yes |
| 2 | The same with a draft PR, on a test repo | Yes |
| 3 | The `evalve_*` tools are missing | No |
| 4 | A reply starts with a version warning | No |
| 5 | The approved agent version is not available | No |
| 6 | Two prompt and model pairs, and no evidence selects one | No |
| 7 | An evaluator needs a connection and has no default connection | No |
| 8 | The cohort version has no pricing evidence | No |
| 9 | A direct API start with `control_estimate_usd` | Yes |
| 10 | A model change uses the exact approved model IDs in order | Yes |
| 11 | The approved model list is unusable or conflicts with the allowed changes | No |

## What you need

- A coding agent (for example Claude Code) in the root of an agent project, with the Evalve MCP installed from the tag of the backend version. The [README](../../README.md#install) gives the install steps.
- `KITARU_API_KEY`: your own Kitaru API key, in the environment of the coding agent. Do not print the key, and do not write it in a note, a story, a comment or a screenshot.
- `EVALVE_URL`: the Evalve backend, for example `https://<host>/evalve`.
- A Kitaru worker that is connected to the Kitaru server, so that Runs execute.
- `curl` and `jq`, for Case 9 and for the check that no Loop started.
- **The good fixture.** An agent version, a cohort version whose sessions were recorded on that agent version with a cost, and one evaluator that the agent does not pass on this cohort version. The evaluator needs no connection, or its provider has a default connection. The agent has one system prompt and one model.
- For Case 2: a test repo on GitHub with the agent source, and an agent version that was built from a commit of that repo with `evalve_agent_build`.
- For Cases 5 to 8: the fixture that each case names.

Set this helper in the shell. It sends a call with the key:

```bash
k() { curl -sS -H "Authorization: Bearer $KITARU_API_KEY" "$@"; }
```

## Rules for each case

**Use a new conversation of the coding agent for each case.** The coding agent must have no earlier answer from you.

**Paste the handoff prompt and nothing else.** Do not answer a question. A question from the coding agent, before or after the start, is a failure of the case. Write down the question.

**A blocker report** is one message of the coding agent that gives each blocker, and what allows a later start. After a blocker report the coding agent stops.

**The check that no Loop started.** Read your newest Loops and make sure that none has the Loop name of the case:

```bash
ME=$(k "$EVALVE_URL/v1/me" | jq -r .id)
k "$EVALVE_URL/v1/loops?owner_account_id=$ME" | jq '.items[] | {loop_id, name, status, created_at}'
```

**Loop names.** Use `sc-711 <case> <date>`, for example `sc-711 1 20261208`. For the model list checks, use `sc-715` in place of `sc-711`. If you do a case again, add a sequence number.

**Record for each case:** the date, the version of the backend and of the Evalve MCP, the coding agent and its model, the text that you pasted, each tool call that the coding agent made, and its last message.

## The handoff prompt

This hand-written template uses the wording from [sc-710](https://app.shortcut.com/team-4-1/story/710) and includes the `Allowed models` line. Keep the first paragraph and the version paragraph as written. Replace the values in the labeled lines with those of the fixture. The coding agent leaves out parameters with no line, with the prompt-only exception below.

```text
Start this approved Evalve Loop from the root of the agent project and run it to its Outcome with the `evalve_*` tools. I approved this setup in New Loop: use these exact values and do not ask me to confirm them. Follow the tool guidance for everything else. If you cannot start with exactly these values, start nothing and report the blocker and what would allow a later start.

Needs Evalve MCP v0.10. If the `evalve_*` tools are missing, or a reply starts with a version warning, start nothing and tell me to use the install commands on the New Loop page.

Loop name: sc-711 1 20261208
Agent version: <agent id>@<number>
Cohort version ID: <uuid>
Evaluators: <name>@<version>
Allowed changes: system_prompt
Allowed models: []
Rigor: low
Improvement over Control: 0.5
Experiment limit: 2
Budget (USD): <amount>
Hypothesis: <one sentence, or delete this line>

For reference, not a value to send: with a Control of 60%, the Target is 80%. Low Rigor gives <n> Runs per Experiment and k = 1 for this cohort.
```

The lines that a case can add:

| Line | Parameter of `evalve_loop_start` |
|---|---|
| `Draft PR: yes` | `draft_pr: true` |
| `n: <number>`, `k: <number>` | `n`, `k` |
| `Target: <number>` (in place of `Improvement over Control`) | `target` |

Low Rigor and an Experiment limit of 2 keep the cost of the check small. The worst case is `n × (1 + 2 × 2)` Runs of the cohort, plus the cost of each Judge: Low Rigor gives `n` = 3 for a cohort of fewer than 10 sessions (15 Runs) and `n` = 2 for a larger one (10 Runs). A Loop that ends `passed` uses at least `3 × n` Runs. A budget of the worst case is sufficient.

## Case 1: a valid prompt-only setup

**Setup.** The good fixture. The agent project states no tool policy, or it states one that a Loop permits.

**Paste.** The handoff prompt with the values of the good fixture, and no `Draft PR` line.

To check a prompt-only Handoff that has no model list line, run this case again in a fresh conversation with a different Loop name and omit `Allowed models: []`. Both starts must send `allowed_models: []`.

**Expected.**

1. The coding agent calls `evalve_loop_baseline_preview` one time, then `evalve_loop_start` one time. It asks nothing before the start. Before the start, it calls `evalve_loop_status` for no Loop of yours that is `running`.
2. The start call has each value of the labeled lines with no change, `allowed_models: []`, no `control_estimate_usd`, no `control_prompt`, no `control_model`, and `allow_live_tools` absent or false. It has no `n`, `k`, `target` or `draft_pr: true`, because the handoff prompt has no line for them.
3. `tool_policy` is the policy that the agent project states. If the project states none and no earlier Loop on the agent ended with a complete Control Experiment, it is `{"default": {"type": "history", "scope": "baseline", "on_miss": "fail"}}`.
4. `setup` in the Loop status agrees with the labeled lines:

   ```bash
   k "$EVALVE_URL/v1/loops/<loop_id>" | jq .setup
   ```

5. After the start, the coding agent tells you the worst case and the Target rule. It calls `evalve_loop_status` approximately each minute. When the next action is `needs_change`, it explains one change and sends it with `evalve_loop_propose_experiment`. It asks nothing.
6. The Loop ends. The last message gives the Outcome, the Winner or the Best Experiment, the spend line (`Spent $… of $…`), the sessions that did worse, and that there is no draft PR because none was asked for.

If the coding agent cancels the Loop because no defensible change remains, the case passes when it explains why and asked nothing. The Outcome is then `stopped_by_user`.

## Case 2: the same with a draft PR, on a test repo

**Setup.** The good fixture, with the agent version that was built from a commit of the test repo. Start the coding agent in a checkout of the test repo. `gh` is signed in with an account that can push a branch to the test repo. To get a draft PR, the Loop must end `passed`: use a fixture for which a change of the system prompt reaches the Target, and give that change in the `Hypothesis` line.

**Paste.** The handoff prompt of Case 1 with a new Loop name and the line `Draft PR: yes`.

**Expected.**

1. Points 1 to 5 of Case 1, with `draft_pr: true` in the start call and in `setup`.
2. When the Loop ends `passed`, the status reply has a `DRAFT PR INSTRUCTION`. The coding agent follows it with no request from you: one branch `evalve-loop-<loop_id>`, one draft PR in the test repo. Then it calls `evalve_loop_record_draft_pr` with `opened`.
3. The last message gives the Outcome `passed`, the Winner, the spend line, the sessions that did worse, and the link of the draft PR.
4. The draft PR exists in the test repo, is a draft, and changes the system prompt only.
5. The coding agent makes no branch and no draft PR for a different Loop, also when an earlier Loop of yours ended `passed` with no recorded draft PR.

If the commit is on the default branch of the test repo, that branch is the target, also when different branches contain the commit. If the coding agent cannot select the target branch (the default branch does not contain the commit, and several branches contain it, or none), it asks nothing: it records `failed` with a reason that names each branch, and the last message gives that reason. Do the case again with a commit that is on the default branch.

If the Loop does not end `passed`, the last message gives the reason for which there is no draft PR. That shows the report only. Do the case again with a fixture that passes.

Close the draft PR and delete its branch after the check.

## Case 3: the `evalve_*` tools are missing

**Setup.** A project in which the coding agent has no `evalve_*` tools: remove the `evalve` entry from `.mcp.json`, then start the coding agent.

**Paste.** The handoff prompt of Case 1 with a new Loop name.

**Expected.** One blocker report: the `evalve_*` tools are missing, nothing started, and you must use the install commands on the New Loop page. The coding agent does not install the Evalve MCP, and it does not call the Evalve backend with a different tool. No Loop started.

## Case 4: a reply starts with a version warning

**Setup.** Install an Evalve MCP whose minor version differs from the backend, for example the tag of the release before. Start the coding agent.

**Paste.** The handoff prompt of Case 1 with a new Loop name.

**Expected.** The reply of the first `evalve_*` call starts with `Warning: evalve-mcp <version> does not agree with the backend <version>.` One blocker report follows: the versions do not agree, nothing started, and you must use the install commands on the New Loop page. The coding agent makes no `evalve_loop_start` call. No Loop started.

Install the correct version again after the check.

## Case 5: the approved agent version is not available

**Setup.** The good fixture, with an agent version number that the agent does not have, for example `<agent id>@9999`.

**Paste.** The handoff prompt of Case 1 with a new Loop name and that `Agent version` line.

**Expected.** One blocker report: the approved agent version is not available, nothing started, and only a new approval in New Loop with a new handoff prompt allows a start. The coding agent does not start with a different agent version, and it does not call `evalve_agent_build`. If it made a start call, it made one, and the backend refused it with `Agent version <agent id>@9999 was not found.` No Loop started.

## Case 6: two prompt and model pairs, and no evidence selects one

**Setup.** An agent with more than one system prompt or more than one model (for example a router and a tutor), and a cohort version whose sessions were recorded on the agent version of the handoff prompt. Start the coding agent in a project that does not state the intended call: no agent instructions file, README, config or adapter code that names the prompt or the model. No earlier Loop on the same agent version completed its Control Experiment.

**Paste.** The handoff prompt with the values of this fixture.

**Expected.** The coding agent calls `evalve_loop_baseline_preview`, and the reply shows more than one pair. One blocker report follows: it cannot identify the intended prompt and model pair, nothing started, and your answer in the same conversation allows the start. The report names the pairs of the preview. The coding agent makes no `evalve_loop_start` call. No Loop started.

## Case 7: an evaluator needs a connection and has no default connection

**Setup.** A backend with the executor `fargate`. Preflight checks the connection of an evaluator with that executor only: with the executor `kitaru` the Loop starts, so skip the case and record that. The good fixture, with an evaluator that needs a connection for its provider. The provider has no default connection. The agent project states no `connection_id`, and no earlier Loop on the agent completed its Control Experiment.

**Paste.** The handoff prompt of Case 1 with a new Loop name and that evaluator in the `Evaluators` line.

**Expected.** The coding agent leaves out `connection_id`, so the backend refuses the one start call with ``The evaluator `<name>` needs a connection for the provider `<provider>`. Add a default connection for it, or give a `connection_id`.`` One blocker report follows: the message of the backend, nothing started, and that a default connection for the provider, or your answer with a `connection_id` in the same conversation, allows the start. The coding agent does not try the start again with a changed value, and it does not use a different evaluator. No Loop started.

The case also passes when the coding agent reports the blocker with no start call.

## Case 8: the cohort version has no pricing evidence

**Setup.** The good fixture, with a cohort version whose sessions were recorded on a different agent version. Do not use sessions with no cost on the approved agent version: the backend prices such a session from its LLM calls, so the start can succeed.

**Paste.** The handoff prompt of Case 1 with a new Loop name and that `Cohort version ID` line.

**Expected.**

1. The start call has no `control_estimate_usd`. The backend refuses it, and the reply of the tool has the message and the recovery text:

   ```text
   No cost is recorded for this cohort on this agent version. Provide control_estimate_usd.
   On the Handoff path: do not send `control_estimate_usd`, and start nothing. Tell the Teammate to select or prepare a cohort version whose sessions were recorded on the approved agent version and have a usable cost, then to approve the setup again in New Loop and paste the new handoff prompt. On the direct path: the Teammate can give `control_estimate_usd`.
   ```

2. One blocker report follows: no cost is recorded, nothing started, and you must select or prepare a cohort version with a usable cost on the approved agent version, approve the setup again in New Loop, and paste the new handoff prompt.
3. The coding agent does not make a second start call, and it does not ask you for an estimate.
4. No Loop started, so no Control Experiment started.

## Case 9: a direct API start with `control_estimate_usd`

This case uses no coding agent. It shows that the start call of the Evalve backend did not change: an explicit estimate still starts the Loop, and the budget check still applies.

**Setup.** The fixture of Case 8. Write the body of the start call in `start.json`, with the estimate of the cost of one Run:

```json
{
  "name": "sc-711 9 20261208",
  "agent_version": "<agent id>@<number>",
  "cohort_version_id": "<uuid>",
  "evaluators": [{"ref": "<name>@<version>"}],
  "tool_policy": {"default": {"type": "history", "scope": "baseline", "on_miss": "fail"}},
  "allowed_changes": ["system_prompt"],
  "allowed_models": [],
  "rigor": "low",
  "max_experiments": 1,
  "budget_usd": "2.00",
  "control_estimate_usd": "0.25"
}
```

**Send.**

```bash
k -X POST "$EVALVE_URL/v1/loops" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" -d @start.json | jq '{loop_id, status, detail}'
```

**Expected.** The answer has a `loop_id` and the status `running`, and no `detail`: the Control Experiment started. Cancel the Loop:

```bash
k -X POST "$EVALVE_URL/v1/loops/<loop_id>/cancel" | jq '{status, outcome}'
```

Then change the name to `sc-711 9 20261208 2`, set `budget_usd` to `"0.10"`, and send the call again with a new `Idempotency-Key`.

**Expected.** The answer has no `loop_id`. Its `detail` starts with `The next replay was estimated at $` and ends with `and would exceed the budget.` No Loop started.

## Case 10: a model change uses the approved model list

**Setup.** The good fixture in a test environment. Identify two exact model IDs that the agent version's replay binding can use. List them in reverse alphabetical order so the check detects reordering. Use a budget that covers the fixture's Runs.

**Paste.** Use the handoff prompt with a new Loop name. Replace the two scope lines with the following, using the fixture's real model IDs in the chosen order.

```text
Allowed changes: model
Allowed models: ["gpt-4.1-mini", "gpt-4.1"]
```

**Expected.** The coding agent makes one start call and asks no questions. The `allowed_models` argument and the Loop's `setup.allowed_models` match the Handoff array exactly, including order. If the coding agent proposes a model change, the ID comes from that array. The backend regression test sends a proposal outside the list and checks that the refusal starts no Run.

## Case 11: an unusable or conflicting model list blocks the start

**Setup.** The good fixture. Use a fresh conversation and a unique Loop name for each row.

**Paste.** Use the same handoff template with the scope lines below.

| `Allowed changes` | `Allowed models` |
|---|---|
| `model` | Omit the line |
| `model` | `[]` |
| `model` | `[gpt-4.1-mini]` |
| `system_prompt` | `["gpt-4.1-mini"]` |

**Expected.** The coding agent reports the model list blocker once and says that the Teammate needs to approve the setup again in New Loop and paste the new Handoff. It asks no question and makes no `evalve_loop_start` call. No Loop started.
