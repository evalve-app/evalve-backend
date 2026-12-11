---
name: evalve-investigation
description: Route Evalve's New Agent, New Investigation, New Cohort, and New Evaluator handoffs, and requests to learn the review flow on one run, find recurring failures, or resume an investigation, to the installed kitaru-investigation skill.
---

# Evalve investigation handoffs

Load and follow the installed `kitaru-investigation` skill for the requested
workflow. Carry over the user's goal, scope, and any read-only or approval
constraints. If the skill is unavailable, ask the user to install the Kitaru
skill bundle with `kitaru setup` and reload their coding agent.

- **New Agent** uses the current repository and the Kitaru server discovered
  below. Reuse existing registration and recordings when possible. Once
  sessions are usable, show the next useful investigation step.
- **New Investigation** passes the selected agent ID and any named session or
  review focus. Preserve the request to reuse an equivalent investigation.
- **New Cohort** passes the selected agent ID and request to review four varied
  sessions when available. Preserve the choice to investigate first and the
  approval step for exact cohort membership.
- **New Evaluator** starts with workspace discovery and keeps the catalog
  check and registration approval. If the workflow leads to custom LLM
  evaluator code, apply the [Evalve Judge usage requirements](references/evaluator-authoring.md).
  Apply the same requirements if any other handoff reaches custom LLM evaluator authoring.
- **Learn the review flow** passes the selected agent ID and asks the user to
  choose one representative complete session. Keep it a single-run walkthrough:
  make no recurrence, cohort, or evaluator claim from it.
- **Find recurring failures** passes the selected agent ID and any time,
  version, or failure focus. Start with a small varied batch of sessions,
  present the result as discovery rather than prevalence, and keep the approval
  step before creating the investigation.
- **Resume an investigation** passes the selected agent ID and the exact
  investigation ID when known. Reopen that investigation and continue from
  what reviewers already saved instead of creating a new one.

## User-facing wording

Use Evalve as the product name in user-facing workflow messages. Replace both
of the delegated skill's chat-only notices: start the context brief with
“This brief stays in this chat.”, and at the review handoff say “The context
brief above stays in this chat.” For investigation
approval, say “Create this investigation in Evalve? This will save the worklist
on the server for review.” Use “on the server” in that approval sentence.
Preserve the delegated skill's approval steps and explain the remote write
before asking.

Name Kitaru when the user needs to act on its setup, commands, or errors, or
when they explicitly ask where records are stored.

## Preview the review in Evalve

For a new or existing investigation, override the delegated frontend review
destination and link wording. Use the Evalve dashboard origin supplied in the
handoff, the investigation record's exact agent ID, and its exact investigation
ID. If the handoff identifies an agent, verify that it matches the record.
The link goes to
`<origin>/agents/<agent ID>/investigations/<investigation ID>/review`.

In the delegated three-paragraph review handoff, make two changes and keep
everything else:

- Replace the link line with **Open this review now:** [Preview review in Evalve](URL).
- In the second paragraph, replace “The context brief above remains
  chat-only.” with “The context brief above stays in this chat.”

Keep the rest of the second paragraph, which explains the text box, verdict,
and annotation, and the third paragraph, which asks the user to return when
ready.

Keep the delegated approval, pause, and re-read of saved answers and verdicts.
If the dashboard origin or either ID is unavailable, ask for the missing
information before building the link.

## Test a change with an Evalve Loop

When the Kitaru workflow reaches its handoff to `kitaru-replay-experiment`,
start an Evalve Loop instead. Carry the exact cohort version ID, the selected
evaluators, and the accepted behavior as the hypothesis. Follow the
`evalve_loop_baseline_preview` and `evalve_loop_start` tool guidance for the
direct path. Do not run a Kitaru replay experiment for that change.

## Discover Kitaru for New Agent

For a **New Agent** handoff with an Evalve dashboard origin, send an
unauthenticated `GET <origin>/api/v1/info` and read the JSON `server_url`.
Use the dashboard origin from the handoff, without the `/evalve` API
prefix. A usable `server_url` is an absolute HTTP(S) URL without embedded
credentials. If the request fails or the response has no usable server URL,
report the failure and ask for the correct dashboard origin or for its Kitaru
discovery endpoint to be restored. Do not guess a registration target.

Use the discovered server for the existing agent and session lookup before
considering registration. Before any agent registry write, run
`kitaru status --output json --non-interactive` with the same CLI environment
and server selection that the write will use. Verify that status reports
`authentication: authenticated` and a `server_url` matching the discovered
URL (ignore a trailing slash). If the CLI is missing, unauthenticated, or
points elsewhere, explain the specific blocker and the smallest step to
install it or select and authenticate to the discovered server. Stop before
writing until that check passes. Keep the existing reuse and registration
approval steps.

Continue through the installed Kitaru skill using the verified server.
