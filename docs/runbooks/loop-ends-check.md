# End state check: each end state of a Loop, on the backend on AWS

> **Version scope: backend and Evalve MCP 0.6.0 and later**, with the Loop rules of ADR 0010. For a
> release before 0.6.0, use the version of this file at the tag of that release.

This runbook gives the steps for rows 1 to 6 and 8 to 10 of the story [sc-345](https://app.shortcut.com/team-4-1/story/345), with the Loop rules of ADR 0010. The reader is the coding agent of a Teammate. The coding agent calls the `evalve_*` tools of the Evalve MCP, which is connected to the Evalve backend on AWS.

Row 7 (the wait limit) uses the automated tests. It needs no Loop on AWS.

The story sc-345 has the ten rows. It was written for the rules before ADR 0010. Where this runbook and the story differ, this runbook gives the expected results of 0.6.0. Tell the Teammate about each difference that is not in "The rules under test".

| Row | What it shows | Where |
|---|---|---|
| 8, then 1 | An Experiment that does not pass. The limit on Experiments. | Loop A |
| 2 | The budget stop | Loop B |
| 3 | The Loop failure | Loop C |
| 5 | The Control Experiment reaches the target | Loop D |
| 6 | The cancel | Loop E |
| 4 | An Experiment passes, after its confirmation | A Loop A that passed, or Loop F |
| 9 | Live tools | A start that the backend refuses |
| 10 | A budget below one Run estimate | A start that the backend refuses |
| 7 | The wait limit | Three automated tests |

Do Loops A, B and C first. They show rows 1, 2, 3 and 8, which are the most important rows.

## What you need

- The Evalve MCP, connected to the Evalve backend on AWS. The [README](../../README.md) gives the setup steps. Install the same version as the Evalve backend.
- `KITARU_API_KEY`: the Teammate's own Kitaru API key, in the environment. All Loops of this check must have the same Loop owner.
- `KITARU_URL`: the Kitaru server on AWS, with no slash at the end.
- `EVALVE_URL`: the Evalve backend, for example `https://<host>/evalve`. It is the `--server` value of the Evalve MCP.
- A Kitaru worker that is connected to the Kitaru server, so that Runs execute.
- `curl` and `jq`.
- Two fixture sets from the Teammate. A fixture set is a cohort version ID, one evaluator reference (`name@version`) and a replay tool policy.
  - **The set that fails:** the agent does not pass the evaluator on this cohort version.
  - **The set that passes:** the agent passes the evaluator on each session of this cohort version with no change, in each Run.
- For Loop F only: a system prompt that makes the agent pass each session of the set that fails.

The tool policy must not use `passthrough`, because the Evalve backend refuses live tools. The Evalve backend permits only the type `static`, and the type `history` with the scope `baseline`.

This runbook names no fixture. Ask the Teammate for the values if you do not have them.

Do not print the key. Do not write the key in a note, a story, a comment or a screenshot. Use the variable `$KITARU_API_KEY` in each command. Do not use `curl -v` or `set -x`, because they print the key.

Set this helper in the shell. It sends a call with the key:

```bash
k() { curl -sS -H "Authorization: Bearer $KITARU_API_KEY" "$@"; }
```

The check starts approximately fifteen Runs on the Kitaru worker. Tell the Teammate before you start.

## Rules for all Loops

**Terms.** The Control Run is the first Run of the Control Experiment. A retry Run is a second Run that the Evalve backend starts when it cannot score a Run. A Kitaru run is the record in Kitaru of one Run. A Kitaru experiment is the record in Kitaru of one Experiment. The other terms (mean pass^k, target, confirmation) are in `GLOSSARY.md` of `evalve-deploy`.

**The rules under test** (ADR 0010):

- **The target is fixed at the start.** The start call can give `target`, a mean pass^k from 0 to 1. With no target, the backend uses 100%. `setup.target` in the status shows it, as `"1"`. No call sets or changes the target after the start.
- **Each Experiment gets `n` complete Runs.** A Run has no colour: its `outcome` is `complete` or `incomplete`. A failed session does not end an Experiment. After its `n` Runs, the mean pass^k of the Experiment decides. The target comparison rounds the mean and the target to two decimals.
- **After the Control Experiment, the Loop does not wait for a person.** When the mean of the Control Experiment reaches the target, the Loop ends as `completed` / `already_passing`. Else `next.action` becomes `needs_change` at once, with `needs.experiment: 1` and `needs.idle_deadline` 24 hours after the last Control Run.
- **An Experiment that reaches the target gets confirmation.** Its `state` becomes `confirming`, and it gets `n` new Runs. It passes only when the mean of the new Runs alone also reaches the target. Then `state` is `passed`, and the Loop ends as `completed` / `passed`. Else `state` is `not_passed`, and the Loop asks for the next change.

**Do one Loop at a time.** Do the three proofs (see "Proofs after an end state") immediately after each end state.

**Loop names.** Use `sc-345 <id> <date>`. `<id>` is the Loop letter (`A` to `F`), `row9` or `row10`. Example: `sc-345 A 20261117`. If you start a Loop again, add a sequence number: `sc-345 C 20261117 2`. Two `running` Loops on one agent cannot have the same name.

**Setup values.** Use these values for each `evalve_loop_start` call, unless the section of the Loop gives a different value:

| Parameter | Value |
|---|---|
| `cohort_version_id`, `evaluators`, `tool_policy` | From the fixture set that the section names |
| `allowed_changes` | `["system_prompt"]` |
| `allowed_models` | `[]` |
| `n` | `1` |
| `k` | `1` |
| `target` | Do not send it. The backend uses 100% (`"1"`). |
| `max_experiments` | `2` |
| `budget_usd` | The Run estimate multiplied by 6 |

With `n: 1`, each Experiment and each confirmation is one Run, so the check stays small. With these values, the stop under test ends the Loop, unless a Run costs much more than its Run estimate. The start result has `worst_case.runs: 5`: one Control Run, and one Run and one confirmation Run for each of the two Experiments.

**The Run estimate.** The Evalve backend estimates the cost of each Run before it starts the Run. Read the Run estimate of a fixture set in `experiments[0].runs[0].estimated_cost_usd`, in the result of a start or of a status call. For the first Loop on a fixture set, you do not know the Run estimate. Ask the Teammate for a budget that is sufficient for six Runs.

**If the start returns a refusal text:**

- "No cost is recorded for this cohort on this agent version. Provide control_estimate_usd." Add `control_estimate_usd` with an estimate from the Teammate. Then start again.
- "The next replay was estimated at $… and would exceed the budget." The budget is too small. The text gives the Run estimate. Start again with a larger budget and a sequence number. The Evalve backend keeps no Loop of a refused start (see row 10).

**If a Loop other than Loop B ends with `budget_reached`.** The Runs cost more than the Run estimate, or retry Runs used the budget. Record the Loop as an observation. Start the Loop again with a larger budget and a sequence number.

**The status call drives the Loop.** Each `evalve_loop_status` call from the Loop owner does one step of a `running` Loop: it collects a finished Run or starts the next Run. No tool waits. Call `evalve_loop_status` each minute until the result shows the expected values.

**Tool results.** A tool returns the JSON of the backend route. For a refusal, the tool returns the refusal text only, with no status code. The text identifies the refusal. If a result starts with a line about versions, install the correct version of the Evalve MCP.

**"The backend cannot answer now (503)."** Wait one minute. Then do one of these:

- For `evalve_loop_start`: call `evalve_loop_list` first. If a Loop with your name is in the list, the start was successful. Use the `loop_id` of that Loop. If not, call `evalve_loop_start` again.
- For each other tool: call the same tool again.

**A different result.** If a result differs from the expected result, record the result that you got. Then continue with the next Loop. Do not try to correct the Evalve backend.

## The backend version

Read the health route:

```bash
curl -sS "$EVALVE_URL/health" | jq '{status, version, image}'
```

**Expected:** `status` is `ok`, and `version` is `0.6.0` or later. Record `version` and `image`.

If the version is earlier, stop. Tell the Teammate.

## Loop A: an Experiment that does not pass (row 8), then the limit on Experiments (row 1)

Use the set that fails. Use the setup values of the table, with `max_experiments: 2`.

Each proposal in this Loop must be a system prompt that does not correct the failed cases. The two prompts must be different from each other.

1. Call `evalve_loop_start` with the name `sc-345 A <date>`. **Expected:** `status` is `running`, `next.action` is `collect`, and `setup.target` is `"1"`. Record `loop_id`.
2. Record the Run estimate from `experiments[0].runs[0].estimated_cost_usd`. Loop B needs it.
3. Call `evalve_loop_status` each minute. **Expected:** `status` stays `running`, and `next.action` becomes `needs_change` with `needs.experiment: 1`. `experiments[0].state` is `complete`, and `experiments[0].mean` rounds to less than `1.00`. `needs.idle_deadline` is set. No step between the Control Run and `needs_change` asks for a target.
4. Call `evalve_loop_propose_experiment` with `experiment: 1`, a `change` sentence and the first `system_prompt`. **Expected:** the result has an `experiment_id`.
5. Call `evalve_loop_status` each minute. **Expected for row 8:** `status` is `running`, `next.action` is `needs_change`, `needs.experiment` is `2`, `experiments[1].state` is `complete`, and `runs.used` is `2`. Record these values for row 8.
6. Call `evalve_loop_propose_experiment` with `experiment: 2`, a `change` sentence and the second `system_prompt`. **Expected:** the result has an `experiment_id`.
7. Call `evalve_loop_status` each minute. **Expected for row 1:** `status` is `completed`, `outcome` is `max_experiments`, and `runs.used` is `3`. The reason text is "The limit on Experiments was reached." `winner` is `null`. `best_experiment` names an Experiment, or `no_experiment_did_better` is `true`.
8. Do the three proofs.

If a proposed Experiment reaches the target, its `state` becomes `confirming`, and the next actions are for its confirmation Run. If the confirmation Run also reaches the target, the Loop ends with `completed` and `passed`. That Loop shows row 4. Do the three proofs on it. Record it for row 4. Then start Loop A again with a sequence number. If the confirmation Run does not reach the target, `state` is `not_passed`, and the Loop asks for the next change. Continue with the next step.

If the Loop ends with `already_passing`, the Control Run reached the target, and the fixture set does not fail. Tell the Teammate.

## Loop B: the budget stop (row 2)

Use the set that fails. Set `budget_usd` to the Run estimate from Loop A plus `0.01`.

The Evalve backend refuses a Run when the accounted cost plus the Run estimate is more than the budget. With this budget, the Control Run starts. With `n: 1`, the Control Experiment has one Run. The first Run of Experiment 1 does not start, if the Control Run cost more than `0.01`.

1. Call `evalve_loop_start` with the name `sc-345 B <date>`. **Expected:** `status` is `running`, and `next.action` is `collect`. Record `loop_id`.
2. Call `evalve_loop_status` each minute. **Expected:** `next.action` becomes `needs_change` with `needs.experiment: 1`.
3. Read `spend.accounted_usd`. This is the accounted cost of the Control Run. If it is `0.01` or less, the proposal of step 4 needs one more parameter. Add `estimate_usd` with the value of `budget_usd` plus `0.01`. Record that you added it.
4. Call `evalve_loop_propose_experiment` with `experiment: 1`, a `change` sentence and a new `system_prompt`. **Expected:** the tool returns the text "This Experiment did not start because the Loop ended." Record the text.
5. Call `evalve_loop_status`. **Expected for row 2:** `status` is `completed`, and `outcome` is `budget_reached`. The reason text starts with "The next replay was estimated at" and ends with "would exceed the budget."
6. Make sure that Experiment 1 started no Kitaru run. **Expected:** `experiments[1].experiment_id` is `null`, and no Run of Experiment 1 has a `run_id`. Record `runs.used`.
7. Do the three proofs. For the proof "No more Runs", use the Control Experiment, because Experiment 1 has no Kitaru experiment.

### If Loop B takes a different path

**The Loop ends before a proposal is possible.** The status shows `completed` and `budget_reached`, with the reason text "The replay budget was reached." The Control Run cost as much as the budget, or more.

1. Record this Loop as an observation.
2. Start Loop B again with a sequence number. Set `budget_usd` to `spend.accounted_usd` of this Loop plus `0.01`.
3. If the same path occurs again, tell the Teammate.

**The proposal starts a Run.** The result of the proposal has an `experiment_id`.

1. Call `evalve_loop_cancel` on this Loop.
2. Start Loop B again with a sequence number.
3. In the proposal, add `estimate_usd` with the value of `budget_usd` plus `0.01`. Record that you added it.

## Loop C: the Loop failure (row 3)

Use the set that fails. Use the setup values of the table.

Two incomplete Runs in a row in the Control Experiment end the Loop as `failed`. An incomplete Run is a Run that the Evalve backend cannot score. The Evalve backend cannot score a Run that Kitaru cancelled. You cancel two Kitaru runs.

Cancel each Kitaru run immediately after it starts. A Run on a small cohort can end before the cancel arrives.

1. Call `evalve_loop_start` with the name `sc-345 C <date>`. **Expected:** `status` is `running`, and `next.action` is `collect`. Record `loop_id`.
2. Read the ID of the Kitaru run in `experiments[0].runs[0].run_id`. Set it as `RUN_ID` in the shell.
3. Cancel the Kitaru run. Do not call `evalve_loop_status` before this step. The command prints the status code. A `409` shows that the Kitaru run ended before the cancel.

   ```bash
   k -X POST -o /dev/null -w '%{http_code}\n' "$KITARU_URL/api/v1/experiment-runs/$RUN_ID/cancel"
   ```

4. Read the Kitaru run until its status is `canceled`. Kitaru writes this word with one "l". If the status is not yet `canceled`, read it again after 5 seconds.

   ```bash
   k "$KITARU_URL/api/v1/experiment-runs/$RUN_ID" | jq -r '.status'
   ```

5. Call `evalve_loop_status` one time. This call collects the cancelled Run and starts the retry Run. **Expected:** `status` is `running`, `next.action` is `collect`, and `runs.used` is `2`. `experiments[0].runs[0].result.outcome` is `incomplete`. An incomplete Run is not one of the `n` Runs, so `experiments[0].state` stays `running`.
6. Read the ID of the Kitaru run of the retry Run in `experiments[0].runs[1].run_id`. Set it as `RUN_ID`.
7. Do steps 3 and 4 again for this Kitaru run.
8. Call `evalve_loop_status`. **Expected for row 3:** `status` is `failed`, and `outcome` is `error`. The reason text is "Two Runs in a row could not be scored."
9. Do the three proofs.

If a Run ended before your cancel, the status of the Kitaru run is `completed`. The Loop cannot show row 3. Call `evalve_loop_cancel` on it. Then start Loop C again with a sequence number.

## Loop D: the Control Experiment reaches the target (row 5)

Use the set that passes. Use the setup values of the table. Do not send `target`: this Loop shows that the default target of 100% applies.

1. Call `evalve_loop_start` with the name `sc-345 D <date>`. **Expected:** `status` is `running`, `next.action` is `collect`, and `setup.target` is `"1"`. Record `loop_id`.
2. Call `evalve_loop_status` each minute. **Expected for row 5:** `status` is `completed`, `outcome` is `already_passing`, and `runs.used` is `1`. `experiments[0].mean` is `1` or rounds to `1.00`. The Control Experiment gets no confirmation, and the Loop has no Experiment 1.
3. Do the three proofs.

If the next action becomes `needs_change`, a session of the Control Run failed, and the mean is below 100%. The fixture set does not pass. Call `evalve_loop_cancel` on the Loop. Then tell the Teammate. Do not start the Loop again with a lower target: the row checks the default.

## Loop E: the cancel (row 6)

Use the set that fails. Use the setup values of the table.

1. Call `evalve_loop_start` with the name `sc-345 E <date>`. **Expected:** `status` is `running`, and `next.action` is `collect`. Record `loop_id`.
2. Read the ID of the Kitaru run in `experiments[0].runs[0].run_id`. Set it as `RUN_ID` in the shell.
3. Call `evalve_loop_cancel` immediately. Do not call `evalve_loop_status` before this step. **Expected for row 6:** `status` is `cancelled`, and `outcome` is `stopped_by_user`. The Evalve backend writes `cancelled` with two "l".
4. Read the Kitaru run. **Expected:** the status is `canceled`. If the status is not yet `canceled`, read it again after 5 seconds.

   ```bash
   k "$KITARU_URL/api/v1/experiment-runs/$RUN_ID" | jq -r '.status'
   ```

5. Do the three proofs.

If the Kitaru run shows `completed`, the Run ended before the cancel. The Loop is `cancelled`, but it does not show that the Evalve backend cancels a Kitaru run. Record this Loop as an observation. Then start Loop E again with a sequence number.

## Row 4: an Experiment passes

A Loop of 0.6.0 or later that ended with `completed` and `passed` shows this row. A Loop of an earlier release does not show it, because it had no confirmation. You must be the Loop owner, because the proof "The refusal" needs the key of the Loop owner. Use the first of these Loops that you have:

1. **A Loop A that ended with `passed`.** See the end of the Loop A section.
2. **Loop F.** See the next section.

## Loop F: an Experiment passes (row 4)

Do this Loop only if you have no other Loop for row 4.

Use the set that fails. Use the setup values of the table. You also need the system prompt that passes.

1. Call `evalve_loop_start` with the name `sc-345 F <date>`. **Expected:** `status` is `running`, and `next.action` is `collect`. Record `loop_id`.
2. Call `evalve_loop_status` each minute. **Expected:** `next.action` becomes `needs_change` with `needs.experiment: 1`.
3. Call `evalve_loop_propose_experiment` with `experiment: 1`, a `change` sentence and the `system_prompt` that passes. **Expected:** the result has an `experiment_id`, and `base_experiment` is `0`.
4. Call `evalve_loop_status` each minute. **Expected:** after the first Run of Experiment 1, `experiments[1].state` is `confirming`, and `next.action` is `replay` or `collect` with `experiment: 1`: the confirmation Run. The Loop is still `running`: a mean that reaches the target on the first Runs alone does not pass.
5. Call `evalve_loop_status` each minute. **Expected for row 4:** `status` is `completed`, and `outcome` is `passed`. `experiments[1].state` is `passed`, and `experiments[1].runs` has two complete Runs. `winner.experiment` is `1`. `winner.mean` is the mean of the first Run, and `winner.confirmation_mean` is the mean of the confirmation Run alone. Both reach `setup.target`.
6. Do the three proofs.

If Experiment 1 does not reach the target, or its confirmation Run does not, the next action is `needs_change` again. One more proposal is possible before the limit on Experiments. Ask the Teammate for a different system prompt.

## Row 9: live tools

The Evalve backend refuses a start that permits live tools. It refuses before the preflight, so it creates no Loop.

1. Call `evalve_loop_list`. Record the `loop_id` of the first item. It is your newest Loop.
2. Call `evalve_loop_start` with the name `sc-345 row9 <date>` and `allow_live_tools: true`. Use the set that fails and the setup values of the table. **Expected for row 9:** the tool returns the text "Live tools are disabled for Loops in v1." The result has no `loop_id`. Record the text.
3. Call `evalve_loop_list` again. **Expected:** the first item has the same `loop_id` as in step 1. No Loop has the name `sc-345 row9 <date>`.

## Row 10: a budget below one Run estimate

The Evalve backend refuses a start whose first Control Run estimate is more than the budget. It refuses before it saves a Loop, so it creates no Loop and no Kitaru experiment.

1. Call `evalve_loop_list`. Record the `loop_id` of the first item.
2. Call `evalve_loop_start` with the name `sc-345 row10 <date>`. Use the set that fails and the setup values of the table. Set `budget_usd` to half of the Run estimate from Loop A. **Expected for row 10:** the tool returns a text that starts with "The next replay was estimated at" and ends with "would exceed the budget." The result has no `loop_id`. Record the text.
3. Call `evalve_loop_list` again. **Expected:** the first item has the same `loop_id` as in step 1. No Loop has the name `sc-345 row10 <date>`.

Do not do the three proofs for row 10.

## Proofs after an end state

Do these three proofs for each Loop that shows one of rows 1 to 6. Do them only after the Loop is at an end state.

### 1. No more Runs

1. Call `evalve_loop_status`. Record `runs.used`.
2. Wait one minute. Call `evalve_loop_status` again. **Expected:** `runs.used` is the same.
3. Find the last Experiment of the Loop that has an `experiment_id`. Set that ID as `EXPERIMENT_ID` in the shell. Count the Runs of that Experiment that have a `run_id`.
4. Read the Kitaru runs of that Kitaru experiment, one time:

   ```bash
   k -G "$KITARU_URL/api/v1/experiment-runs" \
     --data-urlencode "filter={\"field\":\"experiment_id\",\"op\":\"eq\",\"value\":\"$EXPERIMENT_ID\"}" \
     | jq '.items | length'
   ```

   **Expected:** the number is equal to the count from step 3.

### 2. The refusal

1. Call `evalve_loop_propose_experiment` on the Loop. Use the number of the last Experiment plus 1 as `experiment`. Send a `change` sentence and a `system_prompt` that the Loop did not use.
2. **Expected:** the tool returns the text "The Loop is not waiting for this Experiment." The result has no `experiment_id`. Record the text.

### 3. The Evalve MCP and the API agree

1. Set the `loop_id` as `LOOP_ID` in the shell. Then call the API with the key of the Loop owner:

   ```bash
   k "$EVALVE_URL/v1/loops/$LOOP_ID" | jq '{status, outcome}'
   ```

2. **Expected:** `status` and `outcome` are the same as in the result of `evalve_loop_status`.

Do not make this call on a `running` Loop. A call from the Loop owner drives the Loop.

## Row 7: the wait limit

A Loop that waits for a change for more than 24 hours ends with `cancelled` and `stopped_idle`. This is also the wait for the first change after the Control Experiment. The Loop did not finish, so it names no best Experiment. Three automated tests show this. Do not change `waiting_since` in the database on AWS.

From a checkout of `evalve-backend` on `main`:

```bash
python3 -m venv .venv && .venv/bin/pip install .
.venv/bin/python -B -m unittest discover -s tests -v \
  -k test_a_status_call_after_24_hours_stops_the_loop \
  -k test_a_change_after_the_limit_is_refused_and_starts_no_run \
  -k test_late_proposal_expires_the_wait_without_starting_an_experiment
git rev-parse --short HEAD
```

**Expected:** the output shows `Ran 3 tests` and `OK`. Record the names of the three tests and the commit.

These tests need no database.

## Record the result

Write the results in one comment on the story sc-345. Do not write them on a PR.

Start the comment with these lines:

- The date of the check.
- `version` and `image` from the health route.
- The fixture IDs of the two sets: the cohort version IDs and the evaluator references.
- For row 7: the names of the three tests and the commit on which they passed.
- Each observation.

Copy this table into the comment. Then complete it.

| Row | Method | Loop | Loop ID | Status | Outcome or next action | Refusal text | No more Runs | API agrees |
|---|---|---|---|---|---|---|---|---|
| 1 Limit on Experiments | AWS, Evalve MCP | A | | | | | | |
| 2 Budget stop | AWS, Evalve MCP | B | | | | | | |
| 3 Loop failure | AWS, Evalve MCP | C | | | | | | |
| 4 An Experiment passes after confirmation | AWS, Evalve MCP | | | | | | | |
| 5 The Control Experiment reaches the target | AWS, Evalve MCP | D | | | | | | |
| 6 Cancel | AWS, Evalve MCP | E | | | | | | |
| 7 Wait limit | Automated tests | none | | | | | | |
| 8 Experiment that does not pass | AWS, Evalve MCP | A | | | | | | |
| 9 Live tools | AWS, Evalve MCP | none | | | | | | |
| 10 Start refusal for the budget | AWS, Evalve MCP | none | | | | | | |

How to complete the table:

- **Rows 1 to 6:** the Loop ID, the status and the outcome from `evalve_loop_status`. In "Refusal text", write the text from proof 2. In the last two columns, write pass or fail for proofs 1 and 3.
- **Row 2:** also write the text that the proposal returned in step 4 of Loop B.
- **Row 6:** also write the status of the Kitaru run.
- **Row 4:** also write `winner.mean` and `winner.confirmation_mean`.
- **Row 8:** the Loop ID of Loop A, the status `running` and the next action `needs_change`.
- **Rows 9 and 10:** the refusal text, and that `evalve_loop_list` showed no new Loop.

The comment must have no key, no token and no full request body. If a result differs from the expected result, add the reason text of the Loop and the tool result.

## Bug stories

Each result that differs from the expected result gets a story in Shortcut:

- The type is bug, in the epic 26.
- The labels are `ms:mcp-with-backend-on-aws`, `repo:backend` and `needs-triage`.
- The story has a "relates to" link to sc-345.

Do not correct the problem in this check. An observation gets no bug story, unless the Teammate decides that it is a bug.

## After the check

The Loops and their Kitaru experiments stay on the Kitaru server and in the Evalve backend. Do not delete them.

Make sure that no Loop of this check is `running`:

1. Call `evalve_loop_list` with `status: running`.
2. Compare each `loop_id` in the list with the `loop_id` values that you recorded in this check.
3. Call `evalve_loop_cancel` only on a Loop that has a `loop_id` from this check.

Do not cancel a Loop because of its name. A Loop from a different check can also have a name that starts with `sc-345`. A cancel also cancels the Kitaru run of that Loop.

If a start returned no `loop_id` (see "The backend cannot answer now (503)"), find the Loop by its full name, with the date and the sequence number.
