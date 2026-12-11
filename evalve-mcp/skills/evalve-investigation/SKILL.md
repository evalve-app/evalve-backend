---
name: evalve-investigation
description: Route Evalve's New Agent, New Investigation, New Cohort, and New Evaluator handoffs to the installed kitaru-investigation skill.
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
