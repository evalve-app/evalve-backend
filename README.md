# evalve-backend

The Evalve backend stores loop data. It runs on the same server as Kitaru and keeps its tables in its own database on the same PostgreSQL instance.

The backend applies pending schema migrations before it starts serving requests. Its Loop store preserves committed Loops, Experiments, and Runs across backend restarts.

## Routes

Every route sits under `/evalve`, so one hostname can serve Kitaru and Evalve.

| Route | Sign-in | What it does |
| --- | --- | --- |
| `GET /evalve/health` | None | `200` with `"database": "ok"` when the backend can query its database. `503` when it can't. Both include `version` and `image`, so a deployment can confirm which build is serving. |
| `GET /evalve/v1/me` | Kitaru credential or dashboard session | `200 {"id": "...", "name": "..."}` for the Kitaru account behind the credential. |
| `POST /evalve/v1/loops/{loop_id}/task/poll` | Secret of the Loop task | The Assignments of the open Run of the Loop, for the Supervisor in the Loop task. See [The secret of a Loop task](#the-secret-of-a-loop-task). |
| `POST /evalve/v1/agent-images/push-credential` | Kitaru credential or dashboard session | A short-lived ECR credential that can push to the one agent image repository, for `evalve build`. See [The push credential for agent images](#the-push-credential-for-agent-images). |
| `GET /evalve/v1/agent-versions/{agent_version_id}/model-catalog` | Kitaru credential or dashboard session with access to the version | The compatible models and freshness status for New Loop. See [Model catalog](#model-catalog). |

The [Loop API contract](openapi/evalve-backend.json) covers start, list, status, Run evidence, Experiment proposals, cancellation, the final report, and the [result of the draft PR](#the-result-of-the-draft-pr). Signed-in accounts can read all Loops. The list is newest first and supports an optional `owner_account_id` filter. Only the Loop owner (the account that started a Loop) can propose, cancel, drive or refresh it, or record the result of its draft PR. A status call with a Bearer credential of the Loop owner drives the Loop: it records a finished Run and starts the next Run. A status call with a dashboard session of the Loop owner refreshes the Loop: it records a finished Run and applies an end state, and it starts no Run. A status read by another account returns stored results.

Each Loop list item includes `control_mean` once Control has a reliability score. It includes `winner_mean` once a confirmed Experiment passes the Loop. That value is the Winner's initial score. Both fields are decimal strings at the same precision as the detail response, or null when unavailable.

A Loop moves forward only when its owner calls: a start, a status call, a change, or a cancel. Each call takes the Loop's lock, does at most one step in Kitaru with the caller's own key, and returns. The backend has no Kitaru key and no background task, and it never stores or logs the caller's key. When Kitaru can't answer, the call returns `503` and the next call tries again. When another call holds the Loop's lock, a status call returns the stored state.

### Verdicts and N/A

Each selected evaluator sets the verdict. The backend holds no threshold and reads no labels (ADR 0010, points 9 to 15).

- **An evaluation with no verdict is an N/A.** An evaluator can write several results for one session. Each result with a verdict must be a pass, and a result with no verdict is ignored. The evaluation is an N/A only when no result has a verdict.
- **The Control Experiment decides where an evaluator applies.** When a Run of the Control Experiment gives an N/A for a session, the result of that evaluator for that session does not count in that Run and in each later Run. Each Run still replays each session, and each evaluator still runs on it. The evidence of a Run marks a result that does not count with `"counts": false`. A session with no result that counts also gets `"counts": false`, and it is neither passed nor failed. An incomplete Run decides nothing.
- **Where an evaluator applies, an N/A after the Control Experiment is a fail.**
- **An evaluator that applies to no session leaves the settings of the Loop** when the Control Experiment ends and the Loop waits for a change, so it does not run in later Experiments. The Control Experiment in the status lists it in `removed_evaluators`, with the reason. When no evaluator applies to any session, the Loop ends as `failed` / `error`, with the next action `stop_no_evaluator` and the reason in words.
- **A missing result is not an N/A.** When an evaluator has no result for a session after an error, the Run is `incomplete` and gets a retry. Its `run_error` names the session and the evaluator, unless Kitaru gave an error for the run.
- **The backend reads no evaluation of the original sessions.** A cohort with no evaluation is accepted.

## Loop start settings

`POST /evalve/v1/loops` accepts `rigor`, `n`, `k`, `target`, `improvement_over_control`,
`max_experiments`, and `budget_usd`.
The settings `required_consecutive_greens` and `max_runs` are no longer accepted.

| Rigor (n, k) | 1–9 sessions | 10–50 sessions | 51+ sessions |
| --- | --- | --- | --- |
| Low | (3, 1) | (2, 1) | (2, 1) |
| Medium (default) | (5, 2) | (4, 2) | (3, 2) |
| High | (10, 3) | (6, 3) | (5, 3) |

- `n` and `k` independently override the Rigor defaults. Both must be positive integers and
  `k` must not exceed `n`. Both values are fixed after start. Confirmation is a second set of `n` Runs.
- `target` is an optional absolute Target from 0 through 1. `improvement_over_control` sets the
  share of the Control Experiment's shortfall from 1.0 that a candidate must remove. It must be greater than 0
  and at most 1. Supply at most one of these fields. If both are omitted, the share defaults to 0.75.
- `max_experiments` is a required positive integer with no default. The Control Experiment does not
  count for this limit. Its replacement outcome is `max_experiments`.
- The positive budget remains a check before each Run. A start whose first Control Run estimate exceeds
  the budget gets `422` before any Loop is saved, Experiment is created in Kitaru, or Run starts.
  A budget that covers the first Run need not cover the entire Control Experiment or the projection.
- `draft_pr` is a strict boolean, `false` when omitted. `true` asks for a Draft PR at the end of a
  `passed` Loop (ADR 0011 in `evalve-deploy`). The backend saves the value in `setup.draft_pr`, and it
  makes no call to GitHub. The preflight reads the commit that the pinned agent version was built from:
  `run_spec.env.EVALVE_COMMIT`, 40 hexadecimal characters. With `draft_pr: true` and no valid commit,
  the start gets `422` before any Loop is saved or Run starts: "The agent version `<version>` records
  no commit, so the Loop cannot get a draft PR. Build the agent version again with the tool
  `evalve_agent_build`." With `draft_pr: false`, a missing commit does not stop the Loop.

The Loop status has `source_commit`, the commit that the preflight read, and `agent_name`, the name of
the agent at the start. `source_commit` is `null` when the agent version records no valid commit. Each
is `null` for a Loop that started before the backend had these fields; such a Loop has
`setup.draft_pr: false`.

### The result of the draft PR

The coding agent of the Loop owner makes the Draft PR and reports the result with
`PUT /evalve/v1/loops/{loop_id}/draft-pr`. The backend stores the report on the Loop and gives it in the
Loop status as `draft_pr`, which is `null` until a report arrives. The backend makes no call to GitHub: it
checks only the form of the report. The Loop stays `passed` for each report. The reply is the Loop detail.

The body is `{state, reason?, branch?, commit?, url?}`:

| `state` | Necessary fields | Meaning |
| --- | --- | --- |
| `opened` | `branch`, equal to `evalve-loop-<loop_id>`; `commit`, 40 hexadecimal characters; `url`, of the form `https://github.com/<owner>/<repo>/pull/<number>`. No `reason`. | The draft PR exists. The record is final. |
| `not_created` | `reason`, not empty | A draft PR must not be made. The record is final. |
| `failed` | `reason`, not empty | An error that a later try can pass. A later report replaces the record. |

A `not_created` or `failed` report can also have `branch`, `commit` and `url`, in the same form. The owner
in `url` starts with a letter or a digit, and the repo is not a name of only dots. A `reason` has no NUL
character.

A field that is `null` is the same as a field that the body does not have: the backend stores neither.
Each other difference makes a different body. For example, the same `commit` in upper case is a different
body.

- `404`: the Loop does not exist.
- `403`: the caller is not the Loop owner, or it uses a dashboard session. Only a Bearer credential of the
  Loop owner can report. This check comes before the check of the body, also when the body is not JSON.
- `409`: the Loop is not `completed` with the outcome `passed`, or `setup.draft_pr` is `false`, or the
  stored record is `opened` or `not_created` and the body is different.
- `422`: the body does not have the form above.
- The same body again gets `200` and changes nothing.

Both a successful start (`201`) and an identical retry (`200`) return `worst_case`, in addition to the
Loop detail. For `n = 5`, `max_experiments = 6`, and an initial Run estimate of $0.10:

```json
{"worst_case": {"runs": 65, "estimated_cost_usd": "6.50"}}
```

`runs` is `n * (1 + 2 * max_experiments)`: the Control Experiment, plus an initial set and possible
Confirmation for each changed Experiment. It counts complete Runs only. `estimated_cost_usd` multiplies
that count by the initial Control Run estimate. Preflight fills missing model-call prices from the
cohort's recorded usage. If every session was recorded on the selected agent version, Preflight scales
the average of fully priced sessions to the full cohort and uses the supplied `control_estimate_usd`
if it is higher. A cohort recorded on other versions, or one with no fully priced session, requires a
supplied estimate. Later prompts and models can cost more. The projection excludes incomplete retries,
AWS infrastructure, and LLM judge costs. There is no time estimate. `runs.max` in Loop details and
reports gives the same complete-Run projection, so incomplete retries can make `runs.used` exceed it.

Start retries keep the same `Idempotency-Key` and settings. A retry with omitted `n` returns the saved
value and original projection without another preflight. Adding an explicit `n` to that retry changes
the input and gets `409`, even if it matches the value that preflight chose.

For the Rigor rollout, let pre-upgrade Loops finish and retire their start keys before deploying.
Reusing a pre-upgrade start key after deployment can return `409`. Starts created after deployment
can still be retried with the same key and settings.

For the 75% Target default rollout, deploy the dashboard with the explicit Target handoff before or
alongside the backend. Regenerate handoff prompts copied from the previous dashboard before starting
a new Loop so the start uses the rule approved in the dashboard. An omitted-Target retry with the
same key and settings can still replay the saved Loop under the former 50% rule. The backend
recomputes Experiment state from stored scores. During rollout, a candidate with a relative 100%
Target that qualified through rounding can lose that qualification while in Confirmation.

Version 0.6.0 releases these Loop rules (ADR 0010) together with
[each Experiment's `n` Runs](#each-experiment-gets-n-runs-and-a-mean-passk),
[the target at start](#the-target), [confirmation](#confirmation-before-a-pass) and
[how a Loop stops](#how-a-loop-stops). Its one schema migration, version 6, changes no stored Loop. The
new settings and outcomes need a fresh database: a Loop of the earlier rules is not converted.

### Each Experiment gets n Runs and a mean pass^k

Each Experiment, the Control Experiment included, gets `n` complete Runs (ADR 0010 points 1, 3 and 8).
A session that fails does not end an Experiment, and an Experiment does not end early because the
target is out of reach. An incomplete Run gets a retry and is not one of the `n` Runs.

- **A Run has no colour.** Its `outcome` is `complete` or `incomplete`. A complete Run reports `passed`
  of `passed` + `failed` sessions passed; a session to which no evaluator applies is in neither count.
  The status has no `green_streak`.
- **A session passes in a Run** when each evaluator that applies to it gives a pass. With `c` passes in
  `n` Runs, its pass^k is C(c, k) / C(n, k). The mean pass^k of an Experiment is the mean over the
  sessions that count.
- **What the Loop does after the `n` Runs.** The Control Experiment follows [the
  target](#the-target). A later Experiment whose mean reaches the target gets
  [confirmation](#confirmation-before-a-pass) before it can pass. Below the target, the Loop stops at
  the limit on Experiments, or asks for the next change. Until SC-615, the `failed_cases` of
  `needs` come from the latest complete Run of the Experiment in which a session failed.
- **Each Experiment in the status** has `state` (see [confirmation](#confirmation-before-a-pass) and
  [how a Loop stops](#how-a-loop-stops)), `mean` before target-comparison rounding, and `sessions` in cohort order.
  Each session has `counts`
  (false when no evaluator applies to it), `passes` and `runs` so far, and `pass_k` and `group`
  (`consistent_pass`, `inconsistent` or `consistent_fail`). `mean`, `pass_k` and `group` are null until
  the Experiment has its `n` complete Runs. The collect of the Run that changes the state stores the
  state in the same write as the result.
- **The open Run in the status has Provisional results** (ADR 0014). The open Run is the Run of a
  running Loop that has no result. Its `provisional` is a list in cohort order with `session_id`,
  `result` and `evaluations` for each session that the collect of the Run would score with what Kitaru
  has now: the session has one Replay, the Replay is `completed`, its result session is `completed`
  with no error, and each evaluator has a result for it. Each other session is not in the list. The
  rules for an N/A and for a result that counts are the rules of a collected Run. A Provisional result
  is not final: the collect of the Run can give the session a different result. It decides nothing: it
  changes no mean, no group, no Experiment state, no spend and no `next`. While Kitaru has the Run and
  the Run is not terminal there, each status call of the Loop owner reads the Replays, the evaluations
  and the result sessions of the Run from Kitaru (three list calls) and stores the list. When that read
  fails, the call still answers, with the list that is stored, and the backend logs the warning "Could
  not read the Provisional results of Loop …" with the kind of the error. A call of an account that is
  not the Loop owner reads nothing from Kitaru and gets the stored list, which can be old.
  `provisional` is `null` for an open Run before the first read, for a Run with a result, and for each
  Run of an ended Loop. Each read applies this rule, and not only the writes: a backend from before
  migration 16 does not clear the column, so after a return to such a backend the database can hold a
  value for a Run that is not open, and no read gives it. The reply of
  `GET /v1/loops/{loop_id}/experiments/{experiment}/runs/{run}` has the same field.

### Confirmation before a pass

A later Experiment whose mean reaches the target on its first `n` complete Runs does not pass yet. It
gets `n` more complete Runs, the confirmation Runs, and it passes only when the mean of those Runs alone
also reaches the target (ADR 0010 points 5, 6 and 28). One good mean can be luck, so the Runs that
chose the Experiment are not also its proof. The Control Experiment gets no confirmation.

- **Which Run is in which set.** The first `n` complete Runs are the first set, and the next `n`
  complete Runs are the confirmation set, in the order of the Runs. An incomplete Run is in neither set.
- **`state`** is `running` until the first `n` complete Runs, then `complete` (no confirmation: the
  Control Experiment, or a mean below the target) or `confirming`. After the confirmation Runs it is
  `passed`, and the Loop ends as `passed`, or `not_passed`, and the Loop asks for the next change.
- **Only the mean decides.** An Experiment passes even when a session did worse than in the Control
  Experiment.
- **During confirmation** the next action is `replay` or `retry`, as for any Run. The budget can end the
  Loop as `budget_reached`, and the Experiment then stays `confirming`. Two incomplete confirmation Runs
  in a row end the Experiment as `incomplete`, as [in its first Runs](#how-a-loop-stops). The limit on Experiments and the
  wait limit do not stop the confirmation Runs: the Experiment is already counted, and the Loop waits for
  no person.
- **The two means stay apart.** `mean` and `sessions` come from the first `n` complete Runs.
  `confirmation_mean` is the mean of the confirmation Runs alone, null until they are all complete. The
  `winner` of a passed Loop has both, as `mean` and `confirmation_mean`.

### What a Loop reports

The backend works out each number of a Loop, while it runs and after it ends (ADR 0010 points 26 to 29).
The status call and `GET /evalve/v1/loops/{loop_id}/report` give them, so the dashboard and the coding
agent read the same numbers and need no data from Kitaru for them. The Loop gives numbers only, and no
statement about the strength of a result.

- **The result of each session in each Run.** `experiments[].runs[].result.sessions` has, in cohort order,
  `pass`, `fail`, `not_counted` (no evaluation counts) or `unscored` (the Run could not score the session),
  the recorded cost of the session in the Run, and for each evaluator its verdict, whether it was an N/A
  and whether it `counts`. The rules are the rules of the passes and the mean, so the two agree. The Run
  evidence route gives the same list.
- **The sessions that did worse.** `worse_sessions` of an Experiment lists each session that passed in
  fewer of its first `n` complete Runs than in the `n` Runs of the Control Experiment. It decides nothing.
- **The cost of each session.** Each session of an Experiment has `cost_usd`, its recorded cost added up
  over each collected Run of the Experiment (incomplete and confirmation Runs too), with `cost_runs`, and
  next to it `control_cost_usd` and `control_cost_runs` from the Control Experiment. It decides nothing.
- **The best Experiment.** `best_experiment` is the Experiment with the highest mean over all of its
  complete Runs, so over `2n` Runs when it had confirmation, when that mean is higher than the mean of the
  Control Experiment. Only an Experiment with its first `n` complete Runs counts, and on a tie the earlier
  Experiment is the best. A running Loop and a Loop that ended as `budget_reached` or `max_experiments`
  name it, and the Loop does not call it a winner. When an Experiment has its first `n` complete Runs and
  no Experiment did better, `best_experiment` is null and `no_experiment_did_better` is true. A Loop that
  passed has `winner` instead, and a Loop that did not finish (`error`, `stopped_by_user`,
  `stopped_idle`) names no Experiment.
- **No lines in Kitaru.** The description of each Kitaru experiment of a Loop is one line,
  `Round <number>: <change>`, with the hypothesis when the Loop has one. The backend writes no
  `Evalve loop:` or `Evalve result:` line. A Skill Loop keeps the lines that its loop skill wrote.

### The Target

An absolute Target takes effect at start. A relative Target becomes available when the Control
Experiment is scored. The backend rounds the Control mean to hundredths, adds the configured share
of the shortfall from 1.0, and rounds the resulting Target to hundredths. For example, Control at 0.62
with the default share of 0.75 gives a Target of 0.91.

- **Target comparisons:** Control and all comparisons against an absolute Target round both the
  score and Target to two decimals before comparing, with halfway values rounded up
  (`0.805 → 0.81`). Candidate qualification and Confirmation also use rounding for relative
  Targets below 1.00. When a relative Target rounds to 1.00, both require an actual score of 1.0.
  For example, Control at 198/200 gives a relative Target of 1.00 with the default share, and a
  candidate or Confirmation score of 199/200 falls short.
- **Control meeting the target** ends as `completed` / `already_passing`.
- **Control below the target** immediately asks for the first change with `next.action: needs_change`.
  `needs.idle_deadline` is 24 hours after the backend collects the last Control Run. Refreshes do not
  restart it. Waiting longer ends as `cancelled` / `stopped_idle`.
- **The actual score stays available.** `setup.target` is the absolute Target if supplied.
  `setup.effective_target` is the threshold used for comparisons, and
  `experiments[0].mean` is the actual Control mean before target-comparison rounding. Candidate and
  confirmation means remain separate. Means retain decimal precision (at least four decimal places;
  repeating values use 28 significant digits), so `0.79996` is not replaced with `0.8000`. The original
  fractions still decide the base, best Experiment and other calculations; only target comparisons
  use two-decimal rounding. Dashboard display precision is specified separately in sc-647.
- **Evidence stays available:** Control session groups, passed-Run counts, evaluator evidence and
  unused-evaluator explanations remain in the Loop detail and Run evidence after Control ends.

### How a Loop stops

ADR 0010 points 24 and 25.

- **Two incomplete Runs in a row** in the Control Experiment end the Loop as `failed` / `error`. In a later
  Experiment they end that Experiment, which gets the `state` `incomplete`. It counts for the limit on
  Experiments, its change cannot be tried again, and the Loop asks for the next change (or stops at the
  limit). Two Experiments in a row that end in this way end the Loop as `failed` / `error` with a reason.
  An incomplete Run counts for no other limit. Its cost against the budget is unchanged: its estimate, or
  $0 when no worker claimed an agent task of it.
- **A failed start of a Loop task** is not an incomplete Run, and it does not end an Experiment. In each
  Experiment, the Loop ends as `failed` / `error` after three failed starts in a row, after a 4xx refusal
  from AWS that is not throttling, and after a failed start that cannot succeed in a new attempt.
- **The outcomes and their status.** `completed`: `passed`, `already_passing`, `budget_reached` and
  `max_experiments` (the Loop finished and has a result). `cancelled`: `stopped_by_user`, and
  `stopped_idle` at the wait limit for a change. `failed`: `error`.

### Model-call spend

When a Kitaru session total is missing, the backend uses recorded model-call prices and fills gaps from
the recorded token counts. An empty list of model-call records counts as $0 only when Kitaru also
reports zero model calls. The bundled `genai-prices` catalog uses the call's recorded start time when
available. Overrides in `pricing.py` take precedence and ship in a backend release.

Each Run reports `kitaru_cost_usd` and `repriced_cost_usd`. Their sum is `recorded_cost_usd` and
`cost_usd`. If any call stays unpriced, `cost_incomplete` stays true and the budget normally charges
the larger of the known cost and the Run estimate. Missing prices alone leave the scoring outcome
intact. `Spend.repriced_usd` sums the backend-calculated portion across collected Runs. Run evidence
and Experiment reports include session costs when the session total can be fully recovered.

## Evalve MCP

`evalve-mcp` is a second package in this repository, in [`evalve-mcp/`](evalve-mcp). It is a local MCP server through which a Teammate's coding agent runs Loops. The coding agent starts it as a subprocess on the Teammate's machine. It calls this backend over HTTPS with the Teammate's own Kitaru key. It has no Loop rules, it does not import the backend code, and it never runs on AWS.

### Install

Run these steps in the agent repository.

1. Read the backend version. The route needs no credential.

   ```bash
   curl https://<host>/evalve/health
   ```

2. Add the package from the Git tag of that `version`. The tag and the `uv.lock` of the agent repository pin the version. The package is not on PyPI.

   ```bash
   uv add "evalve-mcp @ git+https://github.com/evalve-app/evalve-backend@v<version>#subdirectory=evalve-mcp"
   ```

3. Configure Evalve MCP and install the investigation skill.

   ```bash
   uv run evalve-mcp setup --server https://<host>/evalve
   ```

   The command writes this entry in the `.mcp.json` of the current directory. It creates the file when the file is missing, and it changes only the `evalve` entry. When the file is not valid JSON, the command stops and changes nothing.

   ```json
   {
     "mcpServers": {
       "evalve": {
         "command": "uv",
         "args": ["run", "evalve-mcp", "--server", "https://<host>/evalve"]
       }
     }
   }
   ```

   The entry holds no key, so the file is safe to commit. The same command installs the bundled skill for all supported clients as described below. Rerun setup after a package upgrade to refresh the skill.

4. Set `KITARU_API_KEY` in the environment in which Claude Code starts. This is the same variable that Kitaru uses. The server sends the key to the backend as a Bearer token and never prints or logs it. The key is required for Loop tools and for builds that publish and register an image.

5. Start Claude Code. The `evalve_*` tools show next to the Kitaru tools.

The server URL must use HTTPS unless the host is localhost. When the server URL changes, run the setup command again with the new URL.

### Install or update the investigation skill

Setup installs the skill automatically. To install or refresh just the skill, run the standalone installer from your agent repository:

```bash
uv run evalve-install-skill
```

The command installs the bundled `evalve-investigation` skill in `.agents/skills` for Codex, Cursor, and Gemini CLI, `.claude/skills` for Claude Code, and `.github/skills` for GitHub Copilot. Use `--client codex`, `cursor`, `gemini`, `claude`, or `copilot` to write only the selected client's location. Rerun the same command after upgrading the package to refresh the skill. Reload the coding agent if it does not pick up the change.

The bundled skill delegates the four dashboard handoffs, plus learning the review flow on one run, finding recurring failures, and resuming an investigation, to the installed `kitaru-investigation` skill. Run `kitaru setup` separately to install the Kitaru skill bundle and configure Kitaru MCP. Evalve adds dashboard discovery for New Agent and Judge usage reporting guidance for custom LLM evaluators. Where the Kitaru workflow would hand off to a replay experiment, the skill starts an Evalve Loop instead.

### Tools

| Tool | Route | What it does |
| --- | --- | --- |
| `evalve_agent_build` | Local | Builds and checks an agent image and, by default, pushes it and registers an agent version. |
| `evalve_loop_baseline_preview` | `GET /v1/loops/baseline-preview` | Reads recorded cohort sessions for the chosen agent version and suggests selectors before starting a Loop. |
| `evalve_loop_start` | `POST /v1/loops` | Starts a Loop and returns it at once. With `draft_pr: true`, the Teammate asks for a draft PR when the Loop passes. |
| `evalve_loop_status` | `GET /v1/loops/{loop_id}` | Returns the status, outcome, next action, and each Experiment with its Kitaru experiment ID. With the Loop owner's Bearer credential, it can record a finished Run and start the next one. For a passed Loop that asked for a draft PR, the owner's reply also has the [draft PR instruction](#the-draft-pr-of-a-passed-loop). |
| `evalve_loop_record_draft_pr` | `PUT /v1/loops/{loop_id}/draft-pr` | Reports the result of the draft PR (`opened`, `not_created` or `failed`) and returns the Loop status. A refusal of the backend is a tool error with its message. |
| `evalve_loop_list` | `GET /v1/loops` | The Loops of the caller, with an optional status filter and a cursor. It reads the caller's account ID from `GET /v1/me` one time. |
| `evalve_loop_propose_experiment` | `POST /v1/loops/{loop_id}/experiments` | Sends one change (`system_prompt` or `model`) for the next Experiment. |
| `evalve_loop_cancel` | `POST /v1/loops/{loop_id}/cancel` | Cancels a Loop. |
| `evalve_loop_run_evidence` | `GET /v1/loops/{loop_id}/experiments/{experiment}/runs/{run}` | The Replays of one Run with their full inputs, replies, and evaluator explanations. |

### Build an agent image

Install Docker or Podman and commit the agent source and Dockerfile so the working tree is clean. Start the MCP server in the agent repository. The build uses the directory where the server was started.

Ask your coding agent to call `evalve_agent_build` with the registered Kitaru agent name and its run command. For example, call it with `{"agent": "studybot", "command": "python agent.py"}`. The tool exposes the options of `evalve build`, including `dockerfile`, `working_dir`, and `no_push` for a local build and check. It uses `KITARU_API_URL` from the server environment or derives the URL from `--server` by removing the trailing `/evalve`. Set values for new Kitaru secrets in that environment before calling the tool.

The call waits for the build to finish. A coding agent with a short tool timeout may stop waiting while the build is still running. A successful registration returns a report containing the agent version ID and number. A build error includes the end of the build log when there is child-process output.

### Run Loops

Each Loop tool takes the fields of the API body as typed parameters and returns the backend JSON with no change, after the version line when there is one. A successful `evalve_loop_status` reply is the exception (see below): its first content block is the JSON alone, so a client can parse it. No tool waits for a Loop to end. After starting a Loop, call `evalve_loop_status` with the same `loop_id` about once a minute while the Loop is running. Stop polling when the Loop ends. Starting the next Run requires a call with the Loop owner's Bearer credential. The dashboard can refresh the Loop.

Before starting, the coding agent calls `evalve_loop_baseline_preview` once and uses the component labels and adapter code to identify the intended prompt/model pair. It supplies `control_prompt` or `control_model` only when the agent has more than one system prompt or more than one model, using the suggested selectors needed to identify the pair. If the intended call or the scope of either override is unclear, it asks the Teammate before starting on the direct path; on the [Handoff path](#the-handoff-path) that is a blocker. The backend derives the Control prompt and model from its Replays and compares supplied selectors with them; a mismatch ends the Loop as `error`.

On the direct path, the coding agent confirms the limits and every name in `allowed_models` with the Teammate before starting. A Loop that allows model changes requires the fixed list; a prompt-only Loop can send `[]`. There is no provider model lookup or model-picking tool. A wrong model name fails in its Experiment.

The Teammate chooses a Rigor (`low`, `medium` or `high`), which sets `n` and `k` for the cohort size. On the direct path, when the Teammate gives no Rigor, the coding agent asks the Teammate for one and recommends Medium. It does not ask for `n`, `k`, `improvement_over_control` or `target` unless the Teammate brings them up; each one overrides the Rigor or the Target rule. Preflight resolves `n` and `k` when the Loop starts. The backend returns the worst-case count, **`n × (1 + 2 × max_experiments)` complete Runs**, and the estimated dollars in the start reply, after the first Run has started; the coding agent tells the Teammate that count. Runs go one at a time. The count excludes incomplete retries.

By default the Target is the mean pass^k of the Control Experiment plus 75% of its shortfall from 100% (`improvement_over_control`, 0.75 by default). It is known only after the Control Experiment; before that, the coding agent reports the rule: "Target: Control + 75% of the shortfall from 100%". To derive it, the backend rounds the Control mean to hundredths, half up, applies the rule, and rounds the result the same way: a Control mean of 0.625 becomes 0.63, and the Target is 0.91. An explicit `target` is an absolute mean pass^k between 0 and 1 that overrides the rule; the backend refuses it together with `improvement_over_control`. The coding agent reports an absolute Target at once. There is no tool to set a target after Control. If the outcome is `already_passing`, the Control Experiment reached that target without a change or confirmation. Otherwise, when the next action is `needs_change`, submit the first change within the wait limit. Control and absolute Target comparisons round both the score and Target to two decimals, halfway up. Candidate evaluation and Confirmation also use rounding for relative Targets below 1.00. When a relative Target rounds to 1.00, both require an actual score of 1.0. Reported means and absolute targets retain their original precision, so meeting the target does not imply every session passed every Run.

When the next action is `needs_change`, `needs.experiment` is the Experiment to propose and `needs.base_experiment` is the base named by the backend; it is not necessarily the last Experiment. The status gives the base's exact system prompt and model. The mean and session groups come from the base's first `n` complete Runs. In cohort order, `failed_cases` shows up to six sessions with their first failed Replay and failure count, and `passing_cases` shows up to three sessions with their first passing Replay. The status includes the wait deadline in `needs.idle_deadline`. If the Loop waits more than 24 hours for a change, it ends as `stopped_idle`.

Before each proposal, the coding agent explains the observed failure, what the agent may have believed and which instruction it may have misread. It separates observations from hypotheses and admits when the evidence does not establish a belief or a misread. It may test an uncertain, evidence-backed hypothesis if it explains why the one change could help; it must not invent a diagnosis. It changes one thing and keeps the rest of the base identical. For an inconsistent session, it makes the instruction impossible to misread, not louder. It sends either the full edited base prompt or one model from `needs.allowed_models`; the backend builds the override from the base and that change.

A new prompt must express a general task rule that makes sense for unseen sessions. It contains no session ID, expected answer or evaluator wording, including cohort-specific answers disguised as examples or paraphrases. The explanation may cite specific evidence, separately from the prompt. Once the Loop starts, the coding agent explains and submits changes autonomously within the confirmed limits, without waiting for approval of each Experiment. These are instructions for the coding agent; there are no automated checks.

After examining the evidence, the coding agent cancels and explains if no defensible permitted prompt or model change remains, including when a fix requires code or tools outside the Loop's scope. Limits are ceilings, not an obligation to spend every Experiment. An unchanged mean alone is not a reason to stop. This uses the existing `cancelled` status and `stopped_by_user` outcome, also when the coding agent stops the Loop; it adds no automatic plateau detection.

When the Loop ends, the coding agent reports the Outcome, the Winner or the Best Experiment, the spend line, the sessions that did worse, and the link of the draft PR or the reason there is none.

When a change passes, `winner` shows the change, with the mean of its first `n` Runs and the mean of its `n` fresh confirmation Runs; both reached the Target. When a limit ends the Loop, `best_experiment` names the Experiment with the highest mean, or `no_experiment_did_better` is true (see [What a Loop reports](#what-a-loop-reports)). The coding agent reports observed regressions alongside aggregate improvement, even when an Experiment becomes the base or meets the target. The backend's mean still decides; this adds no requirement that every session improve.

A successful `evalve_loop_status` reply has these content blocks, in this order; a block is left out when it has no text:

1. The backend JSON, unchanged.
2. The version warning, when there is one (see Versions below).
3. The Rigor, the Target and the spend in words, when the status gives them.
4. The `DRAFT PR INSTRUCTION`, when it applies (see [The draft PR of a passed Loop](#the-draft-pr-of-a-passed-loop)).

The block has these lines:

- `Rigor: Medium (n 5, k 2)`. A Loop stored before Rigor shows `Rigor: not recorded (n 5, k 3)`.
- While `setup.effective_target` is null: `Target: Control + 75% of the shortfall, set after the Control Experiment`.
- After the Control Experiment is scored: `Target: 91% (Control 62% + 75% of the shortfall)`.
- With an absolute `target`: `Target: 90% (absolute)`. A Loop stored with `target: "1.0"` shows `Target: 100% (absolute)`.
- `Spent $1.20 of $5.00 (includes $0.30 Judge cost estimate)`. A Loop with no Judge estimate, or one stored before Judge pricing, shows `Spent $1.20 of $5.00`. A Judge whose cost is not included is named in `warnings`, not in this line.

The PR body of a draft PR gives the Target and the Rigor in the same words, with no spend line.

`needs_change` gives text previews for Replay inputs, replies, and evaluator explanations. Each preview has its own truncation flag and a 1,200-character limit. Prompt text in `needs.overrides_tried` has the same limit. Compact status uses `system_prompt_omitted` on tried edits whose prompt is available through the Experiment prompt route. `needs.system_prompt` gives the full base prompt, and Run evidence returns the full original Replay values.

- **Judge cost.** `evalve_loop_start` takes `judge_models`, the model ID that each LLM Judge calls, keyed by the same evaluator `ref` as in `evaluators`, and `judge_estimate_usd`, a fixed cost per grade for a Judge whose model or price is unknown. The coding agent finds each model in the evaluator's config or code. On the direct path, it asks the Teammate only when it cannot. When neither knows the model, and on the Handoff path with no question, it still sends the evaluator in `judge_models` with the value `"unknown"`, because the backend takes an evaluator that is not in `judge_models` and has no LLM provider for one that calls no LLM, and leaves out its cost with no warning. It leaves out evaluators that call no LLM, because the backend prices every evaluator in `judge_models` as a Judge, and the bundled TypeSafe evaluators, whose model the backend knows. See [sc-701](https://app.shortcut.com/team-4-1/story/701).
- **Warnings.** Show each warning in a start, status or proposal reply to the Teammate word for word, including the suggested action. There are two kinds: a live worker outside this Loop that can take its tasks, and a Judge whose cost is not included in the spend. The Loop continues: do not cancel it because of a warning. A warning does not prevent an outside worker from taking its tasks. See [sc-578](https://app.shortcut.com/team-4-1/story/578) for the worker check and response field.
- **Repeats.** On a `503`, a connection error or a time limit, the server repeats the call after 2 seconds and then after 5 seconds. Then the tool returns a message that says the Loop is not lost. The time limit is 60 seconds for a start and a proposal, and 15 seconds for each other call.
- **One Loop for each start call.** The repeats of one `evalve_loop_start` call send the same `Idempotency-Key`. A second tool call sends a new key, and the backend then answers `409` because the name is in use.
- **Versions.** At startup the server reads `version` from the health route. When the major or minor number differs from its own, each tool result starts with one line that names the two versions and the install command. In a successful `evalve_loop_status` reply, that line is its own content block after the JSON instead. The server continues to work.

### The Handoff path

There are two paths to a Loop. On the **Handoff path**, a Teammate approves a setup on New Loop and pastes the handoff prompt into the coding agent. On the **direct path**, the Teammate asks the coding agent for a Loop with no handoff prompt. The descriptions of `evalve_loop_baseline_preview` and `evalve_loop_start` end with one shared text for the Handoff path. The coding agent identifies the path by the first paragraph of the handoff prompt ("Start this approved Evalve Loop", "I approved this setup in New Loop"), so a change of those words in the dashboard needs a change in `HANDOFF` in `server.py`.

On the Handoff path the coding agent asks no question, before or after the start:

- **The approved setup.** It uses each value of the labeled lines exactly, and it leaves out a parameter that has no line. It never starts with a different agent version, cohort version, evaluator, limit or scope of change.
- **Models.** The `Allowed models` line is a JSON array of model ID strings. When `Allowed changes` includes `model`, the coding agent sends the exact nonempty array as `allowed_models`, in the approved order. The list stays fixed for the Loop. A prompt-only setup may omit the line or give `Allowed models: []`. Both send `allowed_models: []`. A malformed or conflicting list, or a missing or empty list for model changes, requires a new approval and handoff prompt.
- **Values outside the approved setup** (`tool_policy`, the `params` and `connection_id` of each evaluator, `judge_models`, the Control selectors). It finds each one in this order: what the agent project states; the newest earlier Loop on the same agent that has ended and completed its Control Experiment (`setup` in its status; Control selectors only from a Loop on the same agent version); the default. It reads no running Loop for this, because a status call with the key of the Loop owner moves a running Loop and can start a Run of it. If the preview still shows multiple candidate pairs and compact status omitted the Control prompt, it reads Experiment 0 using `evalve_loop_experiment_prompt` on the earlier Loop on the same agent version. It uses the selectors from the single candidate that matches the resolved prompt and model. It makes no draft PR for the earlier Loop.
- **Defaults.** `tool_policy` is `{"default": {"type": "history", "scope": "baseline", "on_miss": "fail"}}`, and never live tools. Evaluator `params` and `connection_id` are left out. A Judge whose model is not found is sent as `"unknown"`, with no `judge_estimate_usd`. No Control selector is sent, unless the preview shows more than one prompt and model pair.
- **Blockers.** A blocker is a reason for which the coding agent does not start the Loop. When a value of the approved setup cannot be used, only a new approval in New Loop and a new handoff prompt allow a start. When a value outside the approved setup is not resolved, the Teammate's answer in the same conversation allows the start. The coding agent reports each blocker that it knows before the start in one message, then stops. It makes no start call to find more blockers, and after a refused start it does not try again with changed values.
- **After the start.** It cancels a Loop with no defensible change, makes the draft PR and shows each warning with no request from the Teammate. This applies to the Loop that the handoff prompt started, and to no other Loop. It selects the target branch as the draft PR instruction says: the default branch when it contains the commit, and if not, the one remote branch that contains it. Only when the default branch does not contain the commit, and several branches contain it, or none, the draft PR instruction has a question about the target branch. The coding agent does not send it: it reports `failed` with a reason that names each branch, and it gives that reason in the final report. A target branch from the Teammate allows a later try.

`evalve_loop_start` adds a recovery text to two refusals of Preflight, after the message of the backend. Each other reply is unchanged.

| The message of the backend has | The recovery text says |
| --- | --- |
| `No cost is recorded for this cohort on this agent version.` | On the Handoff path: do not send `control_estimate_usd`; the Teammate selects or prepares a cohort version whose sessions were recorded on the approved agent version and have a usable cost, approves the setup again and pastes the new handoff prompt. On the direct path: the Teammate can give `control_estimate_usd`. |
| `records no commit, so the Loop cannot get a draft PR.` | On the Handoff path: do not call `evalve_agent_build` and do not start with a different agent version. The Teammate approves the setup again with **Create a draft PR** not checked, or builds the agent version again, selects the new version in New Loop, approves, and pastes the new handoff prompt. |

A test reads `src/evalve_backend/preflight.py` and fails when Preflight no longer says one of the two phrases. The runbook [`docs/runbooks/handoff-path-check.md`](docs/runbooks/handoff-path-check.md) has the checks of the Handoff path with a real coding agent.

### The draft PR of a passed Loop

The MCP has no code that calls GitHub, `git` or `gh`. The coding agent of the Loop owner does that work. The MCP carries the opt-in, tells the coding agent what to do, and sends the report to the backend.

1. The Teammate asks for a draft PR. The coding agent starts the Loop with `draft_pr: true`. The parameter is always sent as a boolean, `false` when it is omitted.
2. When the Loop ends `completed` with the outcome `passed`, `evalve_loop_status` adds a `DRAFT PR INSTRUCTION` as the last content block, after the backend JSON. The JSON block is unchanged. The instruction appears only when all of these are true: `setup.draft_pr` is true; the `draft_pr` record is absent or has the state `failed`; and `owner_account_id` is the account of the caller (`GET /v1/me`, read once). In each other case the reply has no instruction. When the account cannot be read, the reply has no instruction.
3. The instruction has the steps for the coding agent (a `git worktree`, the commit `source_commit`, one branch `evalve-loop-<loop_id>`, a push with no force, `gh pr create --draft`), the Control prompt and the winning prompt in full, the PR title, and the PR body with the values of the Loop. The coding agent writes only the summary of the prompt change and the sentences of the narrative. When the Winner changed the prompt and the model, the PR changes the prompt only and the body names the model. When the Winner has no prompt change, the instruction says to report `not_created`.
4. The coding agent reports with `evalve_loop_record_draft_pr`: `opened` with `branch`, `commit` and `url`; `not_created` with a `reason`; or `failed` with a `reason`. `opened` and `not_created` are final, so the instruction stops. After `failed`, the instruction comes back on each status call with the reason, and it tells the coding agent to stop and ask the Teammate when it cannot fix the problem.

### Tests

```bash
.venv/bin/pip install -e ./evalve-mcp
.venv/bin/python -B -m unittest discover -s evalve-mcp/tests
```

The tests use a fake backend. They also check each path, method and field that the tools use against [`openapi/evalve-backend.json`](openapi/evalve-backend.json).

## Model catalog

The model catalog is attached to an agent-version UUID. During a build or a refresh, the deployment CLI resolves the effective first-party OpenAI binding, checks which models the credential can see, and filters them for compatibility. It uses a Kitaru Bearer credential of the agent-version owner. The owner can use an attached secret shared by another teammate when Kitaru grants access.

1. Before discovery, send `PUT /evalve/v1/agent-versions/{agent_version_id}/model-catalog/attempts/{request_id}` with a new caller-generated UUID and an empty body. The response gives the `attempt_number`, start time, and fingerprint of the current run spec and capabilities. Use the same request UUID to retry a lost reply. The backend snapshots the Kitaru metadata of the attached secrets. If `can_publish_models` is false, report `unavailable` for this attempt or start a new attempt to check the binding again.
2. To publish, send `PUT` to the same URL with `/result` appended and include the reservation's `attempt_number`. A successful check uses `status: discovered`, `provider: openai`, and the `run_spec_fingerprint` of the exact Kitaru version response the CLI used to resolve the binding. Set `binding_id` to the attached Kitaru secret UUID and `credential_revision` to the Kitaru `updated` timestamp seen when reading that secret, or null when unavailable. Supply `models` as objects with an exact `id` and optional `display_name`. An empty list records a successful check with zero compatible models. A failed check uses `status: unavailable`, `provider: openai`, and one of the [contract's failure reasons](openapi/evalve-backend.json). The failure report carries no binding ID or model IDs.
3. A saved report or exact retry returns `204`. A report for an older attempt, a different report for the same attempt, or a report against a changed run spec returns `409`. For a successful check, the CLI's fingerprint must match both the reservation and the current Kitaru version. The attached secret revisions must also match at the start and end of discovery. After a binding or run spec conflict, start again with a new attempt UUID.

Compute the fingerprint from the same Kitaru response used to resolve the binding. Use the lowercase hexadecimal SHA-256 of UTF-8 JSON containing just `run_spec` and `capabilities`, each set to null if absent. Use sorted object keys, compact separators, and ASCII escaping. Preserve array order, including the order of the run spec's `secret_ids`.

An attempt can publish its first result for seven days. New reservations prune expired attempts in batches and retain the attempt behind each current catalog. Publication retries use the original request UUID and attempt number. After expiry, use a new request UUID and run discovery again.

Each read authorizes access through Kitaru for the requested version. A `ready` catalog gives the compatible model IDs and the time the discovery began. A pending refresh leaves the saved catalog available while it is fresh. A completed unavailable refresh blocks model changes. A change to the run spec or attached secret revisions makes the catalog stale. When Kitaru cannot report a revision for an attached secret, the catalog expires 24 hours after discovery began. The other read statuses are `missing`, `stale`, `unavailable`, and `empty`. Each gives a reason and an empty list of IDs. The read response exposes neither binding metadata nor provider credentials. The CLI uses the OpenAI key only during discovery, and the backend requests only Kitaru secret metadata.

## Sign-in

Evalve has no accounts of its own. A caller sends the same credential it would send to Kitaru, in one of two ways.

**A key or a token.** The Evalve MCP and scripts use this:

```
Authorization: Bearer <Kitaru API key or token>
```

**The dashboard session.** A browser that signed in to Kitaru through the dashboard sends Kitaru's session cookie and the CSRF token of the login answer:

```
Cookie: evalve_session=<session token>
X-CSRF-Token: <csrf_token>
```

The backend passes the credential to `GET /api/v1/accounts/me` on the Kitaru server named in `EVALVE_KITARU_URL` and accepts the request if Kitaru does. It uses the same credential for each Kitaru call that it makes for the caller.

- **Only the configured Kitaru server is asked.** Nothing in a request can change which server that is.
- **The credential is never stored or logged.** It is passed to Kitaru and dropped. This includes the cookie and the CSRF token.
- **A missing, invalid or expired credential gets `401`.** So does a deactivated account, and a session with a missing or wrong `X-CSRF-Token`.
- **If Kitaru can't answer, the caller gets `503`,** never a pass.
- **The `Authorization` header wins.** When a request has the header and the cookie, the header is the credential and the cookie is ignored. Kitaru uses the same order.
- **Kitaru does the CSRF check.** The backend passes the cookie as a cookie, so Kitaru checks the CSRF token on every request, also on a `GET`. The backend has no CSRF check of its own. That check and the `SameSite=Lax` attribute of the cookie are the protection against cross-site requests.
- **Only the session cookie is passed on.** The backend does not send the caller's other cookies to Kitaru, and it keeps no cookie from a Kitaru answer.
- **Both ways have the same rights, with two exceptions: only a Bearer credential starts a Run, and only a Bearer credential records the result of a draft PR.** `POST /evalve/v1/loops` and `POST /evalve/v1/loops/{loop_id}/experiments` refuse a dashboard session with `403`. A status call with a dashboard session refreshes the Loop and starts no Run. An open browser tab must not start compute. A dashboard session can cancel a Loop. `PUT /evalve/v1/loops/{loop_id}/draft-pr` refuses a dashboard session with `403`, because the coding agent makes the draft PR and reports it.

The browser sends the cookie only to the host that set it. So the dashboard must reach the backend on its own host: `evalve-deploy` sends `/evalve/*` on `dashboard.<hostname>` to the backend. A session lasts 1 hour, and Kitaru does not renew it.

### The secret of a Loop task

One route has a third credential. The Supervisor in a Loop task polls `POST /evalve/v1/loops/{loop_id}/task/poll` for its Assignments and shows the secret of its Loop task:

```
Authorization: EvalveLoopTask <secret>
```

- **Only this route accepts the secret,** and it gives the Assignments of its own Loop only. Each other route answers `401`. A Kitaru credential and a dashboard session get `401` on this route.
- **The route makes no call to Kitaru.** It checks the secret against the hash that the backend stores. The backend never stores or logs the secret.
- **Only the newest Loop task of a running Loop has a valid secret.** Its state is `starting` or `alive`, or its failure is awaiting replacement or cancellation. A task awaiting cleanup receives no Assignments and its polls do not reset failure counters. Cancellation settles before its secret is revoked and ECS stop is attempted; a lost submit reply is reconciled first. An invalid secret gets `401` with no reason.
- **A poll reads state.** The reply has each Assignment of the open Run (`run_id`, `job_id`, `worker_id`, `worker_token`) and `run_deadline`. A second poll gets the same Assignments. The list is empty when no Run is open or the deadline is past.
- **The backend registers the workers.** With the executor setting `fargate`, the call that drives a Loop registers one Kitaru worker for each job of a Run, with the credential of the Loop owner. Each worker claims only the agent task and the evaluator tasks of its job. A dashboard session registers no worker. The Loop steps read the setting `EVALVE_EXECUTOR` from the story of the Loop task ([sc-283](https://app.shortcut.com/team-4-1/story/283)) on; until then they use the Kitaru workers and register nothing, whatever the setting is.
- **A Run has a deadline:** the expiry of its first worker token. Kitaru sets the lifetime (`KITARU_SERVER_WORKER_TOKEN_LIFETIME_SECONDS`, 3600 s by default). After the deadline, the next call from the Loop owner cancels a Run that is still open and records it as incomplete. A Run that finished before the deadline gets its score.
- **Loop tasks have separate failure limits.** Three failed starts in a row end the Loop as `failed` / `error`; an accepted Supervisor poll resets this sequence. Non-throttling AWS 4xx refusals, unsupported Supervisor contracts, and the dedicated missing-Supervisor launch signal end it immediately. Generic exit code 2 is retryable. The backend launch check reserves its missing-file signal by remapping a Supervisor exit with the same code to an ordinary failure. It forwards shutdown signals once and waits for the Supervisor to finish draining its workers.
- **One Run can use three Loop tasks.** The initial task and two replacements count, including replacements that fail to start. After the third becomes unavailable, the backend cancels the Run and records it as `incomplete`. Each Run pins its initial task attempt in the database, including a reused task. If a lost or failed submission settles without creating a Kitaru Run after this allowance is exhausted, the Loop ends as `failed` / `error` with the task-limit reason.
- **Incomplete Runs have claim-based budget accounting.** Zero is charged to the Loop budget only when every agent task is proven unclaimed using Kitaru’s `attempt` field. Requeued tasks still count as claimed. Claimed or unknown history is charged at least the estimate; recorded provider cost remains visible. An incomplete Run is outside the complete-Run projection and still counts toward the two-incomplete limit. This accounting does not waive AWS or provider charges.
- **Status includes `loop_task`** with the saved state, consecutive failed starts, limit, and retry message; it is null with the `kitaru` executor. A driving call inspects a task in ECS at most once when its poll is stale. Temporary ECS status failures defer replacement without changing counters or extending the Run deadline. Dashboard reads do not launch, inspect, or replace tasks.
- **The collect checks which worker ran each task (the `worker_id` check).** With the executor setting `fargate`, each complete Run is checked before its result is stored, whether a session failed in it or not. The backend reads the jobs of the Run and the tasks of each job from Kitaru. A task with the kind `agent` or `evaluator` and the status `completed` must have the worker that the backend registered for its job. If one task does not, the Run is `incomplete`, and its result has `foreign_tasks` (the number of such tasks) and a `run_error` that tells the Loop owner which workers to stop. If the jobs lookup returns 404 after collection, the Run is missing and unscored. Its collected costs, including Judge spend, still count toward the budget. If Kitaru cannot answer, the call answers 503 and stores no result, and the next call collects the Run. If Kitaru refuses the task list, the Loop ends as `failed`. A task shows only the worker of its last attempt.
- **A reply warns about a worker outside the Loop ([sc-578](https://app.shortcut.com/team-4-1/story/578)).** With the executor `fargate`, the replies of start, status and a proposal have a list `warnings`. It names each live worker, of any account, that has no job scope and can take a task of the Loop, and says to stop it or to start it with `--claim importer --claim analyzer`. The warning does not prevent the claim: the Loop continues, and the `worker_id` check makes such a Run `incomplete`. If Kitaru cannot give the worker list, the reply has no warning.
- **The call that collects a Run erases its worker tokens and then deletes its workers in Kitaru.** When Kitaru cannot delete a worker, each later call from the Loop owner tries again. The call that ends a Loop cancels a Run that is still open and deletes each worker that is left. The backend never logs a worker token.
- **A live task's poll with `"last": true` ends its secret.** A task awaiting failure cleanup retains authentication until cancellation or replacement settles.
- **A contract version that the backend does not support gets `409`,** and the Loop task becomes a failed start. The backend supports the versions from `MIN_CONTRACT_VERSION` to `MAX_CONTRACT_VERSION` (1 and 1).

### The push credential for agent images

`evalve build` pushes an agent image with only a Kitaru API key. It calls `POST /evalve/v1/agent-images/push-credential`, with no body, and logs in to ECR with the reply:

```json
{"registry": "<AWS account ID>.dkr.ecr.<region>.amazonaws.com",
 "repository": "<name of the repository>",
 "username": "AWS",
 "password": "<the ECR token>",
 "expires_at": "<time>"}
```

- **Each active Kitaru account can call it,** with a Bearer credential or a dashboard session. The Evalve MCP has no tool for it.
- **The token comes from the push-only role, never from the instance role.** An ECR token is as wide as its caller. With the instance role, the backend assumes the role in `EVALVE_AGENT_IMAGE_PUSH_ROLE_ARN` for 900 s, with the session name `evalve-push-<Kitaru account ID>`, and calls `ecr:GetAuthorizationToken` with the keys of that session. The token lives 12 hours, longer than the session.
- **Each call makes a new session.** The backend stores nothing and has no cache. The reply has `Cache-Control: no-store`.
- **With the executor `kitaru`, the route answers `404`** ("This deployment has no agent image repository.") and makes no AWS call.
- **An AWS error gives `503`** ("AWS could not give a push credential. Try again."). The SDK does not repeat a call.
- **No log line holds the password.** The backend logs the account ID and the expiry of each credential.

### Task size for a Loop on Fargate

For every adapter, the number of sessions in the cohort version determines the Task size when a Loop starts.

| Cohort sessions | CPU | Memory | Replay cap |
| --- | --- | --- | --- |
| 1 | 1 vCPU | 4 GiB | 1 |
| 2–12 | 2 vCPUs | 8 GiB | Up to 10 |
| 13 or more | 4 vCPUs | 8 GiB | Up to 10 |

The backend takes the lowest of the table's Replay cap, the number of sessions, and the configured maximum. Each Loop task uses the Task size saved when the Loop started, including replacements.

### The preflight of a Loop on Fargate

With the executor `fargate`, `POST /evalve/v1/loops` refuses a setup that cannot run on a Loop task. The checks come after the other checks of the preflight, in this order, and each refusal is a `422` with the text below. `<version>` is the `agent_version` of the setup as the caller wrote it, or `<agent ID>@<number>` when the setup has none.

1. **The agent version has an agent image.** `evalve build` writes the digest in `run_spec.env.EVALVE_AGENT_IMAGE_DIGEST` (`sha256:<64 hex>`). "The agent version `<version>` has no agent image. Build an agent image for it with `evalve build`."
2. **The backend supports the contract version of the Supervisor.** `evalve build` writes it in `run_spec.env.EVALVE_SUPERVISOR_CONTRACT_VERSION`, an integer as text. A value that is not an integer of at most 9 digits counts as no contract version: "The agent image of the agent version `<version>` has no contract version of the Supervisor. Build the agent image again." The backend supports the versions from `MIN_CONTRACT_VERSION` to `MAX_CONTRACT_VERSION`: "The agent image of the agent version `<version>` uses contract version N of the Supervisor. The backend supports versions A to B. Build the agent image again."
3. **Each evaluator that needs a key has a connection.** An evaluator of Kitaru with a `connection_schema` needs one: the `connection_id` of the evaluator in the setup must be the ID of a connection, or with no `connection_id`, the provider of the evaluator must have a default connection. "The evaluator `<name>` needs a connection for the provider `<provider>`. Add a default connection for it, or give a `connection_id`." A `connection_id` that is not a UUID gets the same text, with no call to Kitaru. The Loop keeps a `connection_id` in the form that Kitaru writes a UUID (lowercase, with hyphens), so its Runs send the ID that was checked. The workers of a Loop task claim no evaluator task that needs the key of the worker, so without this check the Run would wait until its deadline.
4. **The agent image is in the repository.** The backend calls `ecr:DescribeImages` on the repository of `EVALVE_AGENT_IMAGE_REPOSITORY` with the digest, with the instance role. "The agent image `<digest>` of the agent version `<version>` is not in the repository. Build the agent image again." Each other AWS error gives the `503` of a Kitaru error ("Kitaru could not finish the Loop request. Try again."), and no Loop is made.

A setup that a check of Kitaru refuses makes no AWS call. With the executor `kitaru`, none of these checks runs and the preflight makes no AWS call. The checks do not prove who built the image, because each Kitaru account can write the two values. They also do not check that a connection holds a valid key, that a given connection is for the provider of the evaluator, or a connection that is deleted after the Loop starts.

## Settings

Read from the environment when the process starts.

The backend has no static AWS keys. It reads the instance role from IMDS only. Each AWS call has a connect timeout of 3 s, a read timeout of 10 s and no SDK retry.

| Variable | Required | Default | Meaning |
| --- | --- | --- | --- |
| `EVALVE_KITARU_URL` | Yes | | The deployment's Kitaru server, for example `http://127.0.0.1:8000` |
| `EVALVE_DB_HOST` | Yes | | PostgreSQL host |
| `EVALVE_DB_USER` | Yes | | The backend's own PostgreSQL role. It owns `EVALVE_DB_NAME` and needs no other rights. See [Database setup](#database-setup) |
| `EVALVE_DB_PWD` | Yes | | PostgreSQL password |
| `EVALVE_DB_PORT` | No | `5432` | |
| `EVALVE_DB_NAME` | No | `evalve` | The backend's own database. The `setup-database` command creates it; the backend does not |
| `EVALVE_DB_SSL_MODE` | No | `verify-full` | Use `disable` for a local PostgreSQL without TLS |
| `EVALVE_DB_SSL_CA` | No | | Path to the CA bundle, for example the RDS bundle |
| `EVALVE_HOST` | No | `127.0.0.1` | Address to listen on |
| `EVALVE_PORT` | No | `8100` | Port to listen on |
| `EVALVE_DB_WAIT_SECONDS` | No | `120` | How long startup waits for PostgreSQL |
| `EVALVE_IMAGE` | No | | The image reference this container was started from. The health route reports it |
| `EVALVE_SESSION_COOKIE_NAME` | No | `evalve_session` | The name of Kitaru's dashboard session cookie. It must be the same as `KITARU_SERVER_AUTH_COOKIE_NAME`. An empty value turns cookie sign-in off |
| `EVALVE_EXECUTOR` | No | `kitaru` | `kitaru` or `fargate`. With `kitaru`, the backend reads none of the AWS settings below and makes no AWS call. With `fargate`, it does not start when one of them is missing |
| `EVALVE_AWS_REGION` | With `fargate` | | The AWS region of the deployment, for example `eu-central-1` |
| `EVALVE_AGENT_IMAGE_REPOSITORY` | With `fargate` | | The URI of the one ECR repository of the agent images, `<AWS account ID>.dkr.ecr.<region>.amazonaws.com/<name>` |
| `EVALVE_AGENT_IMAGE_PUSH_ROLE_ARN` | With `fargate` | | The push-only role that the backend assumes to give a push credential |

## Database setup

`python -m evalve_backend setup-database` gives the backend its own role and database. Run it with a user that can create databases and roles, such as the master user on RDS, before the backend starts. A second run changes nothing. Why and what it does: ADR 0005 in `evalve-deploy`.

It reads the backend's database settings, plus:

| Variable | Required | Default | Meaning |
| --- | --- | --- | --- |
| `EVALVE_DB_ADMIN_USER` | Yes | | The user that sets up the role and the database |
| `EVALVE_DB_ADMIN_PWD` | Yes | | Its password |
| `EVALVE_KITARU_DB_NAME` | No | `kitaru` | Kitaru's database, which the role must not reach |

`EVALVE_DB_PWD` may hold only letters, digits, `-` and `_`. The command exits with `0` when the backend can start, `1` on a database error, and `2` on a bad setting.

## Run it locally

You need Python 3.11 or newer, PostgreSQL 16 or newer, and a Kitaru server.

```bash
python3 -m venv .venv
.venv/bin/pip install -e .
```

Set up the role and the database once, with your PostgreSQL superuser as the admin:

```bash
EVALVE_DB_HOST=localhost EVALVE_DB_SSL_MODE=disable \
EVALVE_DB_ADMIN_USER=postgres EVALVE_DB_ADMIN_PWD=postgres \
EVALVE_DB_USER=evalve EVALVE_DB_PWD=evalve-local-password \
.venv/bin/python -m evalve_backend setup-database
```

Then start the backend with the role:

```bash
EVALVE_KITARU_URL=http://localhost:8000 \
EVALVE_DB_HOST=localhost EVALVE_DB_SSL_MODE=disable \
EVALVE_DB_USER=evalve EVALVE_DB_PWD=evalve-local-password \
.venv/bin/python -m evalve_backend
```

Then check it:

```bash
curl http://127.0.0.1:8100/evalve/health
curl -H "Authorization: Bearer $KITARU_API_KEY" http://127.0.0.1:8100/evalve/v1/me
```

## Shutdown and restore

`evalve down` stops the server and takes a final snapshot of the PostgreSQL instance before destroying the infrastructure. The snapshot includes the separate `evalve` database alongside Kitaru's database. Restoring from that snapshot recovers the Loop state committed when the snapshot was taken. When the backend starts, it applies only schema versions missing from the restored database.

That restore requires compatible Loop rules. Version 0.6.0 (the Loop rules of ADR 0010) needs a fresh
database: do not restore a snapshot from a release before 0.6.0 into it. The
[end state check](docs/runbooks/loop-ends-check.md) and the [live check](docs/runbooks/loop-steps-live-check.md)
apply to 0.6.0 and later.

### Proposal evidence

When a Loop needs a change, status includes verdicts and the first page of full failures
from the latest scored Experiment's last failing Run. If it has no failing Run, status
uses its latest scored Run. The response includes exact prompts and models for eligible
bases and compact verdicts in each Experiment's Run results. The first page limits the
bytes of full failure text, and its continuation can start at offset 0 when the first
failure is too large to include. MCP polls with `compact=true`, which includes proposal
prompts once within a text budget. An eligible base with `system_prompt_from_experiment`
shares the prompt shown for that Experiment in the reply. Completed Loops omit historical prompts from
compact status. When a change wins, compact status keeps its exact prompt and includes
the Control prompt if the Loop requested a Draft PR. Use the Experiment prompt route
(`GET /evalve/v1/loops/{loop_id}/experiments/{experiment}/prompt`) to read any omitted
prompt. Use the Run evidence route
to read any Run or continue a failure page with `replays=failed` and its `next_offset`.
This offset is a position in the Run's full Replay order. A later Control verdict can
remove a failure while paging, and the next page still starts at the same Replay position.
The MCP Run evidence tool defaults to failures. Choose `replays=all` to browse passing
and failing Replays. Paged requests limit the bytes of Replay rows. Pass `page_size`
to request fewer rows. When a page provides an `oversized_replay_id`, read it with
`evalve_loop_replay_chunk` and pass its `revision` with each `next_offset` until the
offset is null. The first read of a multi-chunk Replay saves its serialized chunks in PostgreSQL.
Continuation reads reuse those chunks. A newly collected Control Run invalidates the saved
representation because it can change which evaluations count. A change to the serialized
Replay schema or chunk size automatically invalidates the cache, including for finished Loops.
Bump `REPLAY_CHUNK_FORMAT_VERSION` when verdict or serialization logic changes the text
without changing the schema. Restart at zero if the revision changes.
Join the chunk `text` fields in order to recover the Replay JSON, then use the evidence
page's `next_offset` to continue through the Run. Paged responses carry all returned
rows in `evidence` and give the Run-wide `failed_count`.
The proposer can submit an eligible Experiment number and rationale with its edited prompt
or model. Evalve records the selection on the new Experiment. Without an explicit selection,
the API uses its recommended base. On a retry, omitting the base selects the Experiment
that was recommended for the original proposal. A retry with the same edit and base receives the
original acceptance. If the retry supplies a different rationale, Evalve keeps the
original rationale and lists the difference in the retry notice. Related edits can span sections when they serve one
behavioral goal and preserve unrelated instructions.

## Judge usage reporting

Send one complete usage report to `POST /evalve/v1/evaluator-tasks/{task_id}/usage` before
returning the verdict. Use the Kitaru task bearer token and send a `calls` array covering
all of the task's provider calls. Each entry includes a stable `call_id`, provider, exact
model ID, total input tokens and output tokens. Include cache reads in `cached_input_tokens`
and all cache writes in `cache_write_input_tokens`. These are disjoint parts of `input_tokens`.
For one-hour writes, also send the portion of that write total in `cache_write_1h_input_tokens`.
All three counts default to zero. The provider catalog prices one-hour writes and the remaining writes separately.
Send each call's `started_at` as a timestamp with a UTC offset to select the rate in effect
when it ran. If a call omits it, Evalve uses the time it first received that attempt's report.
Reports stored before receipt times were recorded use the Kitaru verdict or task timestamp.
The endpoint accepts at most 100 calls and 256 KiB per report. When the provider supplies no usable count for a call, omit the report so
collection can use the fallback estimate. If a reported call has zero input and output tokens,
Evalve keeps any known request fee and applies the attempt estimate to the missing usage.
A model billed solely per request has a complete price even with zero tokens.

Evalve verifies the task through Kitaru and stores the report atomically in its own
database. An identical retry returns 204. A report with different usage for the same
task attempt returns 409. Collection uses the reported provider's catalog price, resolving provider
aliases first. A provider absent from the catalog makes that call unpriced.
Scoring and Judge accounting match verdict parameters against the parameters sent to Kitaru.
Submission omits null fields in parameter objects and preserves null elements in arrays.
Matching uses Kitaru's sorted JSON representation, so object key order is irrelevant and
a verdict for `{"strict": 0}` stays separate from one for `{"strict": false}`.
Collection prices each reported attempt once, including
attempts from before a requeue. It also prices reports from Run-owned tasks with a verdict
that was skipped during scoring, or with no verdict on an incomplete Run. A priced report that
identifies its evaluator clears that Judge's Preflight cost warning. Any collected Run with an
unknown cost for the same Judge still contributes a warning. Evalve estimates
reported attempts it cannot price when Kitaru identifies the evaluator and Replay. For a report
with both priced and unpriced calls, Evalve keeps the priced subtotal and adds only the amount
needed to reach the whole-attempt estimate, if higher. It marks the Run cost incomplete because
the exact total is unknown. If a reported attempt has neither a price nor a usable estimate, the Run cost is
incomplete and the conservative Run charge applies. It also estimates a final attempt that wrote a verdict without a report. A temporary failure reading evaluator task history returns 503. The next poll retries
collection before another Run can start. If Kitaru returns only part of the task history,
Evalve retains confirmed spend and uses the available Judge estimate for unconfirmed tasks.
Incomplete costs still receive the conservative Run charge. The next-Run forecast uses the largest
applicable estimate or collected cost.
An unexpected Kitaru account denial during verification is logged as a warning.

### Kitaru task guarantees behind Judge metering

- **One evaluator task per Replay and evaluator version.** Stock Kitaru 0.27.6 creates a
  task with a single result session and plugin version. The task can emit several named
  results for that session. Evalve charges its matching report once so those results
  share the same Judge cost. Recheck this assumption when upgrading Kitaru.
  [Kitaru Replay task creation](https://github.com/zenml-io/kitaru/blob/96dfb8236f09720a3d31a9c3a67cf4ac7e19ca91/src/kitaru/server/application/services/replay_pipeline.py#L340-L363)
- **Task credentials are scoped to one task.** Evalve distinguishes task credentials
  from account and worker credentials before asking Kitaru for the named task. Kitaru
  compares the authenticated task ID to the requested ID, including for sibling tasks
  in the same job. Evalve also checks the task kind and compares the authenticated
  token's attempt with the task's current attempt before storing the report.
  [Kitaru task authorization](https://github.com/zenml-io/kitaru/blob/96dfb8236f09720a3d31a9c3a67cf4ac7e19ca91/src/kitaru/server/application/services/task_service.py#L198-L220)

## Tests

```bash
.venv/bin/python -B -m unittest discover -s tests
```

The tests use a fake Kitaru server and a fake database connection, so they need neither. To also run the database tests against a real PostgreSQL, set `EVALVE_TEST_DB_HOST` (and `EVALVE_TEST_DB_PORT`, `EVALVE_TEST_DB_USER`, `EVALVE_TEST_DB_PWD` if they differ from `5432`, `postgres`, `postgres`). CI does this.

The multi-agent baseline tests use a local router/tutor mock with separate prompts and requested
models. Its adapter applies both replay overrides to the tutor. These tests drive the v1 routes
with the real Loop steps, fake Kitaru, and the memory store; they make no provider calls. Run them
alone with:

```bash
PYTHONPATH=tests .venv/bin/python -B -m unittest -v test_multi_agent_baseline
```

They cover preview selectors, ambiguous and mismatched pairs across Control Replays and Runs,
missing prompts, embedding filtering, and prompt/model candidates that leave the router unchanged.
They do not validate a production adapter's override scope or a live Kitaru deployment.

Regenerate the checked-in OpenAPI contract when a route changes:

```bash
PYTHONPATH=tests .venv/bin/python -c 'import json; from evalve_backend.app import create_app; from helpers import settings; print(json.dumps(create_app(settings()).openapi(), indent=2, sort_keys=True))' > openapi/evalve-backend.json
```

Each `v*` release has this file as the asset `openapi.json`. `evalve-ui` generates its typed client of the backend from that asset, so a change to the file is a change to the dashboard's API.

## Container

```bash
docker build -t evalve-backend .
```

The image runs `python -m evalve_backend` as a non-root user. On the Evalve server it shares the host network, listens on `127.0.0.1:8100`, and Caddy forwards `/evalve/*` to it.

## Publish

The backend image and `evalve-mcp` share one version number and one `v*` tag. Before you tag, set the same version in `pyproject.toml`, in `src/evalve_backend/__init__.py` and in `evalve-mcp/pyproject.toml`. CI fails when the three differ. The tag is also the version that a Teammate installs `evalve-mcp` from.

Publish from the `evalve-app/evalve-backend` repository. The Evalve server pulls the public image from GitHub's container registry by its exact digest.

1. Push a version tag, for example `v0.1.0`. The **Publish image** workflow builds the image and pushes it to `ghcr.io/evalve-app/evalve-backend`.
2. Open the workflow run. Its summary shows the pinned reference, in the form `ghcr.io/evalve-app/evalve-backend@sha256:...`.
3. The first time only: in the package's settings on GitHub, change its visibility to public. The server pulls without signing in.
4. Open a PR in `evalve-deploy` to update `DEFAULT_BACKEND_IMAGE` in `src/evalve/cli.py`. After the pin merges, follow the upgrade steps in the deployment README.

### An image of a branch

To test a branch on a deployment with no release, run the **Publish image** workflow on the branch. The run uses the `publish.yml` of the branch, not of `main`. If the `publish.yml` of the branch does not contain `dev-`, the branch is too old for this: merge `main` into the branch first.

```bash
gh workflow run publish.yml --ref <branch>
```

The workflow pushes the image with the tag `dev-<commit sha>` and makes no release. Only the push of a `v*` tag makes a release. Do not run the workflow on `v0.11.0` or on an older tag: such a run uses the `publish.yml` of the tag, which builds the release again and moves its tag. The image is public, like the image of a release.

The summary of the run shows the pinned reference of the image, in the form `ghcr.io/evalve-app/evalve-backend@sha256:...`. `evalve up --backend-image` accepts this reference and does not accept the tag. To deploy the image and to return to the release, use `evalve up --backend-image`: see the section "Evalve backend" in the README of `evalve-deploy`. The full steps of a test are in the section "Test unreleased changes on the deployment" of that README.
