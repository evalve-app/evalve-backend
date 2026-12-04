# Live check: one Loop on the AWS Kitaru server

> **Version scope: backend 0.6.0 and later**, with the Loop rules of ADR 0010. For a release before
> 0.6.0, use the version of this file at the tag of that release.

This checks the last two acceptance criteria of sc-268, which need a real Kitaru server:

1. With the backend run locally against the AWS Kitaru server, a Loop whose Control Experiment reaches the default target ends in `completed`, and the dashboard still shows it.
2. Kitaru behaves as the Loop steps assume. Part A lists each behaviour.

The tests cover everything else with a fake Kitaru. Use your own Kitaru key. The backend never stores it, and it must not go into notes, tickets or screenshots.

## What you need

- `KITARU_URL`: the AWS Kitaru server, for example `https://kitaru.example.com`, with no trailing slash.
- `KITARU_API_KEY`: your own Kitaru API key (`KITKEY_...`).
- A Kitaru worker connected to that server, so that runs actually execute.
- A cohort version on which the agent already passes its evaluators, on each session in each Run. The Loop has no `target` in its start call, so the backend uses 100% (`"1"`). When the Control Experiment reaches it, the Loop ends with no change and no confirmation. You need:
  - the cohort version ID (a UUID),
  - one evaluator reference (`name@version`) that passes on it,
  - your project's replay tool policy. It must not use `passthrough`, because v1 refuses live tools. The Evalve backend permits only the type `static`, and the type `history` with the scope `baseline`.
- Python 3.11 or newer, `curl`, `jq`, and a local PostgreSQL. With Homebrew: `brew services start postgresql@18`.

Set these in your shell:

```bash
export KITARU_URL=https://kitaru.example.com
export KITARU_API_KEY=KITKEY_...
export COHORT_VERSION_ID=...
export EVALUATOR=policy          # the evaluator's name
export EVALUATOR_VERSION=1
k() { curl -sS -H "Authorization: Bearer $KITARU_API_KEY" "$@"; }
```

## Part A: Kitaru behaviours, before the Loop

Each check prints something to compare. Write down pass or fail for each one.

**A1. The `name` filter on evaluators is an exact match.** It must print one evaluator name:

```bash
k -G "$KITARU_URL/api/v1/evaluators" --data-urlencode "filter={\"field\":\"name\",\"op\":\"eq\",\"value\":\"$EVALUATOR\"}" | jq '[.items[].name]'
```

The same command with the name in upper case must print `[]`. That confirms the match is case-sensitive.

**A2. An evaluator version is read at `/evaluators/{id}/versions/{number}`.** This path comes from the OpenAPI file, not from a live call. It must print the version number:

```bash
EVALUATOR_ID=$(k -G "$KITARU_URL/api/v1/evaluators" --data-urlencode "filter={\"field\":\"name\",\"op\":\"eq\",\"value\":\"$EVALUATOR\"}" | jq -r '.items[0].id')
k "$KITARU_URL/api/v1/evaluators/$EVALUATOR_ID/versions/$EVALUATOR_VERSION" | jq '.version'
```

**A3. Sessions can be filtered by cohort version.** The backend takes this field name from the dashboard's code. The two numbers must be equal:

```bash
k -G "$KITARU_URL/api/v1/sessions" --data-urlencode "filter={\"field\":\"cohort_version_id\",\"op\":\"eq\",\"value\":\"$COHORT_VERSION_ID\"}" --data-urlencode size=500 | jq '.items | length'
k "$KITARU_URL/api/v1/cohort-versions/$COHORT_VERSION_ID" | jq '.session_count'
```

A4 and A5 come after the Loop, because they need a finished run.

## Part B: run the backend locally against AWS

From the `evalve-backend` checkout, at the tag of the release under test (for example `v0.6.0`):

```bash
python3 -m venv .venv && .venv/bin/pip install -e .
EVALVE_DB_HOST=localhost EVALVE_DB_SSL_MODE=disable \
EVALVE_DB_ADMIN_USER=postgres EVALVE_DB_ADMIN_PWD=postgres \
EVALVE_DB_USER=evalve EVALVE_DB_PWD=evalve-local-password \
EVALVE_DB_NAME=evalve_live_check \
.venv/bin/python -m evalve_backend setup-database
EVALVE_KITARU_URL=$KITARU_URL \
EVALVE_DB_HOST=localhost EVALVE_DB_USER=evalve EVALVE_DB_PWD=evalve-local-password EVALVE_DB_SSL_MODE=disable \
EVALVE_DB_NAME=evalve_live_check \
.venv/bin/python -m evalve_backend
```

Leave it running. In a second terminal, with the same exports, check that it answers and knows who you are:

```bash
curl -sS http://127.0.0.1:8100/evalve/health | jq
curl -sS -H "Authorization: Bearer $KITARU_API_KEY" http://127.0.0.1:8100/evalve/v1/me | jq
```

## Part C: one Loop

**C1. Start the Loop.** `n: 1` and `k: 1` give the Control Experiment one Run. The body has no `target`, so the target is 100%, fixed at the start. Put your project's tool policy in `tool_policy`:

```bash
E=http://127.0.0.1:8100/evalve/v1/loops
LOOP=$(curl -sS -X POST "$E" -H "Authorization: Bearer $KITARU_API_KEY" -H "Idempotency-Key: live-check-$(date +%s)" \
  -H "Content-Type: application/json" -d "{
    \"name\": \"sc-268 live check $(date +%Y%m%d-%H%M)\",
    \"cohort_version_id\": \"$COHORT_VERSION_ID\",
    \"evaluators\": [{\"ref\": \"$EVALUATOR@$EVALUATOR_VERSION\"}],
    \"tool_policy\": {\"default\": {\"type\": \"history\", \"scope\": \"baseline\", \"on_miss\": \"fail\"}},
    \"allowed_changes\": [\"system_prompt\"], \"allowed_models\": [],
    \"n\": 1, \"k\": 1, \"max_experiments\": 1, \"budget_usd\": \"1.00\"
  }")
echo "$LOOP" | jq '{loop_id, status, next: .next.action, target: .setup.target, worst_case, detail}'
LOOP_ID=$(echo "$LOOP" | jq -r .loop_id)
```

You should see `status: running`, `next: collect` and `target: "1"`. `worst_case.runs` is `3`: the Control Run, and one Run and one confirmation Run for the one allowed Experiment. A `422` explains what to fix, for example "Provide control_estimate_usd" when the cohort has no recorded cost. Add `"control_estimate_usd": "0.50"` in that case.

**C2. Poll until the Loop ends.** Each status call does one step of the Loop: it collects a finished Run or starts the next Run:

```bash
while :; do
  S=$(curl -sS -H "Authorization: Bearer $KITARU_API_KEY" "$E/$LOOP_ID")
  echo "$S" | jq -c '{status, outcome, next: .next.action, reason}'
  [ "$(echo "$S" | jq -r .status)" != running ] && break
  sleep 60
done
```

**Pass:** the last line shows `"status":"completed","outcome":"already_passing"`. The Loop did not wait for a person after the Control Experiment, and it ran no confirmation: the Control Experiment gets none.

If a session fails in the Control Run, the mean is below 100%, and the Loop asks for the first change at once (`next: needs_change`). That still exercises the steps, but it isn't this check. Cancel the Loop, pick a cohort and evaluator that pass, then start again. An incomplete Run gets a retry.

**C3. The dashboard still shows it.** The dashboard reads the Loop from the backend that it is connected to, so this step needs the released backend on the AWS deployment. Run C1 and C2 against `https://<host>/evalve/v1/loops` instead of the local backend, or skip C3 and write "not checked". Open the Evalve dashboard and find the Loop by its name. **Pass:** the Loop page shows its settings with the target of 100%, the Control Experiment with its mean, and the outcome `already_passing`.

You can also look at the experiment's description in Kitaru. It is one line: the literal text `Round 0: ` and the change. The backend writes no `Evalve loop:` or `Evalve result:` line:

```bash
EXP_ID=$(curl -sS -H "Authorization: Bearer $KITARU_API_KEY" "$E/$LOOP_ID" | jq -r '.experiments[0].experiment_id')
k "$KITARU_URL/api/v1/experiments/$EXP_ID" | jq -r '.description'
```

## Part A, continued: checks on the finished run

```bash
RUN_ID=$(curl -sS -H "Authorization: Bearer $KITARU_API_KEY" "$E/$LOOP_ID" | jq -r '.experiments[0].runs[-1].run_id')
RUN_FILTER="{\"field\":\"experiment_run_id\",\"op\":\"eq\",\"value\":\"$RUN_ID\"}"
```

**A4. `eq` on `experiment_run_id` returns exactly the run's result sessions.** The two lists must be equal:

```bash
k -G "$KITARU_URL/api/v1/sessions" --data-urlencode "filter=$RUN_FILTER" --data-urlencode size=500 | jq '[.items[].id] | sort'
k -G "$KITARU_URL/api/v1/replays" --data-urlencode "filter=$RUN_FILTER" --data-urlencode size=500 | jq '[.items[].result_session_id | select(.)] | sort'
```

**A5. `cost` is in the session list.** Every session must show a `cost`, as a string or `null`:

```bash
k -G "$KITARU_URL/api/v1/sessions" --data-urlencode "filter=$RUN_FILTER" | jq '[.items[] | {id, cost}]'
```

## Record the result

Post these on the PR, not in Shortcut:

- the Loop ID, and the final `status` and `outcome`;
- pass or fail for C3 and for A1 to A5.

Leave out keys, tokens and full request bodies. If a check fails, add the command and the `detail` that Kitaru answered with.

## Clean up

- Stop the backend with Ctrl+C.
- To drop the local database: `dropdb evalve_live_check`.
- The Kitaru experiment stays on the AWS server, where every account can see it. Delete it in Kitaru if your team prefers.
