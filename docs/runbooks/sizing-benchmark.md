# Loop sizing benchmark

Use the sizing benchmark script on a pilot with the Fargate executor and `EVALVE_ALLOW_TASK_SIZE_OVERRIDE=1`. The script uses the Loop owner's Kitaru API key from `KITARU_API_KEY` and AWS credentials with `ecs:DescribeTasks` access to the pilot cluster. The Evalve and Kitaru APIs must share the pilot hostname.

Save a JSON plan with a mode and one or more workloads. Substitute the pinned Agent and cohort versions and evaluators for your pilot workload. Each workload has its own named baseline, a shared Start Loop body that pins the Agent and cohort versions, and at least two arms. The plan has one estimated task duration and one model cost estimate per arm and trial. Estimates cover the whole trial including task cleanup. Allow for replacement attempts when choosing estimates.

```json
{
  "mode": "single_run",
  "region": "us-east-1",
  "cluster": "evalve",
  "workloads": [{
    "name": "studybot",
    "baseline": "standard",
    "loop": {
      "agent_version": "studybot@4",
      "cohort_version_id": "b5109e28-e9ec-433b-8a6a-5ad4043edc1f",
      "evaluators": [{"ref": "policy@1"}],
      "tool_policy": {"default": {"type": "history", "scope": "baseline", "on_miss": "fail"}},
      "allowed_changes": ["system_prompt"],
      "allowed_models": [],
      "budget_usd": "0.50",
      "max_experiments": 1,
      "n": 3,
      "k": 1,
      "target": "0.80"
    },
    "arms": [{
      "name": "standard",
      "task_size": {"cpu": 1024, "memory": 4096, "max_replays": 10},
      "trials": 3,
      "estimated_task_seconds": 180,
      "estimated_model_usd": "0.10"
    }, {
      "name": "wider",
      "task_size": {"cpu": 4096, "memory": 8192, "max_replays": 12},
      "trials": 3,
      "estimated_task_seconds": 120,
      "estimated_model_usd": "0.10"
    }]
  }]
}
```

Preview the launch order and estimated spend before running the plan.

```sh
python scripts/sizing_benchmark.py plan.json --dry-run
python scripts/sizing_benchmark.py plan.json --server https://pilot.example.com/evalve \
  --aws-profile evalve --max-spend 100 --output sizing-report.md
```

Single-Run mode collects the first Control Run and stops the Loop even if the Run is incomplete. For `full_loop`, give each workload two arms with equal trial counts and include a shared `proposals` list of POST Experiment bodies numbered from 1. The Operator chooses these proposals in advance. A trial stops if the Loop requests an unplanned proposal. The script alternates arm order between rounds.

The default prices are Linux/x86 on-demand for Northern Virginia. For another region, supply `prices` in the plan with the list rates `vcpu_hour`, `gib_hour`, and `ipv4_hour` in USD. Fargate uses image-pull start to stop and public IPv4 uses creation to stop as an allocation estimate. Each attempt is rounded up by the second with a one-minute minimum. The cap uses budget-accounted model spend when model costs are incomplete. A trial whose estimate exceeds the remaining allowance is skipped. If a previous trial's cost cannot be bounded, the benchmark stops launching trials. This is an admission limit between trials. Each Loop's own model budget also applies. [AWS Fargate pricing](https://aws.amazon.com/fargate/pricing/) · [AWS public IPv4 pricing](https://aws.amazon.com/vpc/pricing/)

The report measures Start-to-final at the client and tracks cleanup separately. It includes timings for each Run phase, Replay counts, retries, and ECS task attempts. Missing timings are marked unavailable. Promotion compares each arm to the workload's named baseline and requires all planned trials in both arms to have every Run fully scored, at least a 20% reduction in median time, and at most $0.005 more in median Fargate plus IPv4 cost. A Full-Loop trial that reaches its model budget is ineligible. Timeouts and Ctrl-C cancel the active Loop and produce a partial report with the Loop ID and any unconfirmed task stops.
