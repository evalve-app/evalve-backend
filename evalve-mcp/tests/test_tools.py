"""Each tool calls one backend route with the Teammate's key and returns the backend JSON."""

import io
import json
import logging
import os
import tempfile
import unittest

import httpx

from helpers import KEY, LOOP, START, FakeBackend, answer, session, text

ACCOUNT = {"id": "account-1", "name": "alyssa"}
RIGOR_AND_TARGET = ("rigor", "improvement_over_control", "n", "k", "target")
WITHOUT_RIGOR_AND_TARGET = {key: value for key, value in START.items() if key not in RIGOR_AND_TARGET}
DEFAULTS = {"allow_live_tools": False, "draft_pr": False}


class ToolsTest(unittest.IsolatedAsyncioTestCase):
    async def test_status_sends_the_key_as_a_bearer_token_and_returns_the_backend_json(self):
        fake = FakeBackend()
        async with session(fake) as client:
            result = await client.call_tool("evalve_loop_status", {"loop_id": "loop-1"})
        self.assertFalse(result.isError)
        self.assertEqual(json.loads(text(result)), LOOP)
        (request,) = fake.requests
        self.assertEqual((request.method, request.url.path), ("GET", "/evalve/v1/loops/loop-1"))
        self.assertEqual(request.headers["authorization"], f"Bearer {KEY}")

    async def test_the_result_is_the_backend_text_with_no_change(self):
        raw = '{"loop_id":  "loop-1", "spend": {"budget_usd": "5.00"}}'
        fake = FakeBackend(httpx.Response(200, text=raw))
        async with session(fake) as client:
            result = await client.call_tool("evalve_loop_status", {"loop_id": "loop-1"})
        self.assertEqual(text(result), raw)

    async def test_start_sends_the_setup_fields_as_the_api_body(self):
        fake = FakeBackend(answer(201))
        async with session(fake) as client:
            result = await client.call_tool("evalve_loop_start", START | {"hypothesis": "The prompt is too short."})
        self.assertEqual(json.loads(text(result)), LOOP)
        (request,) = fake.requests
        self.assertEqual((request.method, request.url.path), ("POST", "/evalve/v1/loops"))
        self.assertEqual(
            fake.bodies()[0], START | {"hypothesis": "The prompt is too short.", "allow_live_tools": False, "draft_pr": False},
        )
        self.assertEqual(request.extensions["timeout"]["read"], 60)

    async def test_start_forwards_the_exact_model_ids_in_order(self):
        allowed_models = ["provider/zeta:2026-12-01", "provider/Alpha-v2"]
        fake = FakeBackend(answer(201))
        async with session(fake) as client:
            result = await client.call_tool(
                "evalve_loop_start", START | {"allowed_changes": ["model"], "allowed_models": allowed_models},
            )
        self.assertFalse(result.isError, text(result))
        (body,) = fake.bodies()
        self.assertEqual(body["allowed_models"], allowed_models)

    async def test_one_start_call_repeats_with_the_same_idempotency_key(self):
        fake = FakeBackend(answer(503, {"detail": "Try again."}), answer(201))
        async with session(fake) as client:
            await client.call_tool("evalve_loop_start", START)
        first, second = (request.headers["idempotency-key"] for request in fake.requests)
        self.assertTrue(first)
        self.assertEqual(first, second)

    async def test_start_sends_the_rigor_and_target_fields_that_are_given_unchanged(self):
        given = [
            {"rigor": "high", "n": 7, "k": 1, "improvement_over_control": "0.250000000000000001"},
            {"rigor": "low", "improvement_over_control": 0.75},
            {"target": "0.9"},
        ]
        fake = FakeBackend(*(answer(201) for _ in given))
        async with session(fake) as client:
            for fields in given:
                result = await client.call_tool("evalve_loop_start", WITHOUT_RIGOR_AND_TARGET | fields)
                self.assertFalse(result.isError, text(result))
        self.assertEqual(fake.bodies(), [WITHOUT_RIGOR_AND_TARGET | fields | DEFAULTS for fields in given])

    async def test_start_sends_no_rigor_and_target_field_when_none_is_given(self):
        fake = FakeBackend(answer(201))
        async with session(fake) as client:
            result = await client.call_tool("evalve_loop_start", WITHOUT_RIGOR_AND_TARGET)
        self.assertFalse(result.isError, text(result))
        self.assertEqual(fake.bodies(), [WITHOUT_RIGOR_AND_TARGET | DEFAULTS])

    async def test_start_refuses_a_rigor_that_is_not_low_medium_or_high_with_no_request(self):
        fake = FakeBackend()
        async with session(fake) as client:
            for rigor in ("Medium", "extreme", 2):
                with self.subTest(rigor=rigor):
                    result = await client.call_tool("evalve_loop_start", START | {"rigor": rigor})
                    self.assertTrue(result.isError)
        self.assertEqual(fake.requests, [])

    async def test_start_sends_the_opt_in_to_a_draft_pr(self):
        fake = FakeBackend(answer(201))
        async with session(fake) as client:
            await client.call_tool("evalve_loop_start", START | {"draft_pr": True})
        self.assertIs(fake.bodies()[0]["draft_pr"], True)

    async def test_start_sends_draft_pr_false_when_the_parameter_is_omitted_or_false(self):
        fake = FakeBackend(answer(201), answer(201))
        async with session(fake) as client:
            await client.call_tool("evalve_loop_start", START)
            await client.call_tool("evalve_loop_start", START | {"draft_pr": False})
        self.assertEqual([body["draft_pr"] for body in fake.bodies()], [False, False])

    async def test_start_refuses_a_draft_pr_that_is_not_a_boolean_with_no_request(self):
        fake = FakeBackend()
        async with session(fake) as client:
            for value in ("yes", "true", 1, 0):
                with self.subTest(value=value):
                    result = await client.call_tool("evalve_loop_start", START | {"draft_pr": value})
                    self.assertTrue(result.isError)
        self.assertEqual(fake.requests, [])

    async def test_start_forwards_the_judge_models_and_the_judge_estimate_without_change(self):
        judges = {"judge_models": {"policy@1": "gpt-4o"}, "judge_estimate_usd": "0.01"}
        fake = FakeBackend(answer(201))
        async with session(fake) as client:
            result = await client.call_tool("evalve_loop_start", START | judges)
        self.assertFalse(result.isError)
        body = fake.bodies()[0]
        self.assertEqual({key: body[key] for key in judges}, judges)

    async def test_start_refuses_a_judge_estimate_that_is_a_boolean_with_no_request(self):
        fake = FakeBackend()
        async with session(fake) as client:
            for value in (True, False):
                with self.subTest(value=value):
                    result = await client.call_tool("evalve_loop_start", START | {"judge_estimate_usd": value})
                    self.assertTrue(result.isError)
        self.assertEqual(fake.requests, [])

    async def test_start_omits_the_judge_fields_when_they_are_not_given(self):
        fake = FakeBackend(answer(201))
        async with session(fake) as client:
            await client.call_tool("evalve_loop_start", START)
        self.assertNotIn("judge_models", fake.bodies()[0])
        self.assertNotIn("judge_estimate_usd", fake.bodies()[0])

    async def test_start_can_forward_only_the_selector_needed_to_identify_the_pair(self):
        fake = FakeBackend(answer(201), answer(201), answer(201))
        async with session(fake) as client:
            for selectors in ({}, {"control_prompt": "Tutor instructions."}, {"control_model": "gpt-4o"}):
                result = await client.call_tool("evalve_loop_start", START | selectors)
                self.assertFalse(result.isError)
        self.assertEqual(
            [{key: body[key] for key in ("control_prompt", "control_model") if key in body} for body in fake.bodies()],
            [{}, {"control_prompt": "Tutor instructions."}, {"control_model": "gpt-4o"}],
        )

    async def test_start_forwards_an_exact_target_and_returns_the_projection_without_change(self):
        projection = LOOP | {"worst_case": {"runs": 65, "estimated_cost_usd": "6.50"}}
        fake = FakeBackend(answer(201, projection))
        async with session(fake) as client:
            result = await client.call_tool("evalve_loop_start", START | {"target": "0.750000000000000001"})
        self.assertFalse(result.isError)
        self.assertEqual(fake.bodies()[0]["target"], "0.750000000000000001")
        self.assertEqual(json.loads(text(result)), projection)

    async def test_start_refuses_nonpositive_counts_and_booleans_without_calling_the_backend(self):
        fake = FakeBackend()
        async with session(fake) as client:
            for field in ("n", "k", "max_experiments"):
                for value in (0, True):
                    with self.subTest(field=field, value=value):
                        result = await client.call_tool("evalve_loop_start", START | {field: value})
                        self.assertTrue(result.isError)
        self.assertEqual(fake.requests, [])

    async def test_start_refuses_boolean_targets_without_calling_the_backend(self):
        fake = FakeBackend()
        async with session(fake) as client:
            for target in (False, True):
                with self.subTest(target=target):
                    result = await client.call_tool("evalve_loop_start", START | {"target": target})
                    self.assertTrue(result.isError)
                    self.assertIn("target", text(result))
        self.assertEqual(fake.requests, [])

    async def test_start_accepts_numeric_target_boundaries_and_fractional_targets(self):
        fake = FakeBackend()
        async with session(fake) as client:
            for target in (0, 1, 0.5):
                with self.subTest(target=target):
                    result = await client.call_tool("evalve_loop_start", START | {"target": target})
                    self.assertFalse(result.isError)
        self.assertEqual([body["target"] for body in fake.bodies()], [0, 1, 0.5])

    async def test_a_second_start_call_sends_a_new_idempotency_key(self):
        fake = FakeBackend(answer(201), answer(201))
        async with session(fake) as client:
            await client.call_tool("evalve_loop_start", START)
            await client.call_tool("evalve_loop_start", START)
        first, second = (request.headers["idempotency-key"] for request in fake.requests)
        self.assertNotEqual(first, second)

    async def test_a_name_in_use_tells_the_coding_agent_to_list_the_loops(self):
        detail = "Loop name 'Refund policy' is already in use for this agent."
        fake = FakeBackend(answer(409, {"detail": detail}))
        async with session(fake) as client:
            result = await client.call_tool("evalve_loop_start", START)
        self.assertIn(detail, text(result))
        self.assertIn("evalve_loop_list", text(result))
        self.assertEqual(len(fake.requests), 1)

    async def test_list_returns_the_loops_of_the_caller_with_the_filter_and_the_cursor(self):
        page = {"items": [LOOP], "next_cursor": None}
        fake = FakeBackend(answer(200, ACCOUNT), answer(200, page), answer(200, page))
        async with session(fake) as client:
            result = await client.call_tool("evalve_loop_list", {"status": "running", "cursor": "abc"})
            await client.call_tool("evalve_loop_list", {})
        self.assertEqual(json.loads(text(result)), page)
        me, first, second = fake.requests
        self.assertEqual(me.url.path, "/evalve/v1/me")
        self.assertEqual(first.url.path, "/evalve/v1/loops")
        self.assertEqual(dict(first.url.params), {"owner_account_id": "account-1", "status": "running", "cursor": "abc"})
        self.assertEqual(dict(second.url.params), {"owner_account_id": "account-1"})

    async def test_propose_sends_one_change_and_returns_the_experiment_id(self):
        fake = FakeBackend(answer(201, {"experiment_id": "exp-2"}))
        proposal = {"experiment": 1, "change": "Name the refund limit.", "system_prompt": "You are exact."}
        async with session(fake) as client:
            result = await client.call_tool("evalve_loop_propose_experiment", {"loop_id": "loop-1", **proposal})
        self.assertEqual(json.loads(text(result)), {"experiment_id": "exp-2"})
        (request,) = fake.requests
        self.assertEqual((request.method, request.url.path), ("POST", "/evalve/v1/loops/loop-1/experiments"))
        self.assertEqual(fake.bodies()[0], proposal)
        self.assertEqual(request.extensions["timeout"]["read"], 60)

    async def test_cancel_and_run_evidence_call_their_routes(self):
        fake = FakeBackend()
        async with session(fake) as client:
            await client.call_tool("evalve_loop_cancel", {"loop_id": "loop-1"})
            await client.call_tool("evalve_loop_run_evidence", {"loop_id": "loop-1", "experiment": 0, "run": 2})
        self.assertEqual(
            [(request.method, request.url.path) for request in fake.requests],
            [("POST", "/evalve/v1/loops/loop-1/cancel"), ("GET", "/evalve/v1/loops/loop-1/experiments/0/runs/2")],
        )
        self.assertEqual(fake.requests[0].extensions["timeout"]["read"], 15)

    async def test_evidence_tool_forwards_page_size_and_replay_chunk_offset(self):
        fake = FakeBackend(answer(body={"oversized_replay_id": "replay-2"}), answer(body={"text": "chunk"}))
        async with session(fake) as client:
            scope = {"loop_id": "loop-1", "experiment": 0, "run": 1}
            page = await client.call_tool("evalve_loop_run_evidence", scope | {"page_size": 1})
            replay_id = json.loads(text(page))["oversized_replay_id"]
            chunk = await client.call_tool("evalve_loop_replay_chunk", scope | {
                "replay_id": replay_id, "offset": 4000, "revision": "a" * 64,
            })
        self.assertEqual(json.loads(text(chunk)), {"text": "chunk"})
        self.assertEqual(fake.requests[0].url.params["page_size"], "1")
        self.assertEqual(fake.requests[1].url.path, "/evalve/v1/loops/loop-1/experiments/0/runs/1/replays/replay-2/chunk")
        self.assertEqual(fake.requests[1].url.params["offset"], "4000")
        self.assertEqual(fake.requests[1].url.params["revision"], "a" * 64)

    async def test_status_sample_ids_locate_the_full_replay_through_run_evidence(self):
        full_row = {
            "replay_id": "replay-2", "input": {"messages": ["Full input " * 300]},
            "reply": "r" * 3000, "evaluations": {"policy@1": {"explanation": "e" * 3000}},
        }
        status = {"loop_id": "loop-1", "next": {"action": "needs_change", "experiment": 3}, "needs": {
            "base_experiment": 1, "failed_cases": [{"run_number": 2, "replay_id": "replay-2",
                                                  "reply": "r" * 1200, "reply_truncated": True}],
        }}
        fake = FakeBackend(answer(body=status), answer(body={"evidence": [{"replay_id": "other"}, full_row]}))
        async with session(fake) as client:
            status_result = await client.call_tool("evalve_loop_status", {"loop_id": "loop-1"})
            detail = json.loads(text(status_result))
            [sample] = detail["needs"]["failed_cases"]
            result = await client.call_tool("evalve_loop_run_evidence", {
                "loop_id": detail["loop_id"], "experiment": detail["needs"]["base_experiment"], "run": sample["run_number"],
            })
        self.assertTrue(sample["reply_truncated"])
        row = next(row for row in json.loads(text(result))["evidence"] if row["replay_id"] == sample["replay_id"])
        self.assertEqual(row, full_row)
        self.assertEqual(fake.requests[-1].url.path, "/evalve/v1/loops/loop-1/experiments/1/runs/2")
        self.assertEqual(fake.requests[-1].url.params["replays"], "failed")


    async def test_a_loop_id_cannot_change_the_route(self):
        fake = FakeBackend()
        async with session(fake) as client:
            await client.call_tool("evalve_loop_status", {"loop_id": "../me?x=1"})
        self.assertEqual(fake.requests[0].url.raw_path, b"/evalve/v1/loops/..%2Fme%3Fx%3D1?compact=true")

    async def test_the_loop_tools_and_the_descriptions_give_the_poll_rule(self):
        async with session(FakeBackend()) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        self.assertEqual(set(tools), {
            "evalve_loop_start", "evalve_loop_status", "evalve_loop_list",
            "evalve_loop_propose_experiment", "evalve_loop_cancel", "evalve_loop_run_evidence",
            "evalve_loop_experiment_prompt", "evalve_loop_replay_chunk",
            "evalve_loop_baseline_preview", "evalve_agent_build", "evalve_loop_record_draft_pr",
        })
        for name in ("evalve_loop_start", "evalve_loop_status", "evalve_loop_propose_experiment"):
            with self.subTest(tool=name):
                for words in (
                    "No tool waits", "same `loop_id`", "once a minute", "Stop polling",
                    "Bearer credential", "dashboard can refresh", "needs_change", "needs.latest_run", "remaining",
                    "needs.failed_cases", "needs.passing_cases", "samples with shortened previews",
                    "with needs.base_experiment and the sample's run_number",
                    "For passing samples, use replays=all", "system_prompt_from_experiment",
                    "24 hours", "stopped_idle", "already_passing",
                ):
                    self.assertIn(words, tools[name].description)

        # sc-578: the three replies with `warnings` tell the coding agent to show each warning to the Teammate.
        for name in ("evalve_loop_start", "evalve_loop_status", "evalve_loop_propose_experiment"):
            with self.subTest(tool=name):
                for words in (
                    "`warnings`", "Show each warning to the Teammate", "word for word", "The Loop continues",
                    "Judge cost warning",
                ):
                    self.assertIn(words, tools[name].description)
        for name in ("evalve_loop_list", "evalve_loop_cancel", "evalve_loop_run_evidence", "evalve_loop_baseline_preview"):
            with self.subTest(tool=name):
                self.assertNotIn("`warnings`", tools[name].description)

        evidence = tools["evalve_loop_run_evidence"].description
        self.assertIn("Read those rows in evidence", evidence)
        self.assertIn("failed_cases list is empty", evidence)

        # sc-701: the start tells the coding agent how to fill in the Judge fields.
        start = tools["evalve_loop_start"].description
        for words in (
            "`judge_models`", "same `ref` as in `evaluators`", "ask the Teammate only when you cannot find the model",
            "Leave out evaluators that call no LLM", "TypeSafe", "`judge_estimate_usd`",
            "with the value \"unknown\"",
        ):
            self.assertIn(words, start)

        # sc-701: the status tells the coding agent to give the spend line when it reports progress.
        for words in ("Spent $1.20 of $5.00", "When you report progress", "give that spend line as it is"):
            self.assertIn(words, tools["evalve_loop_status"].description)

        status = tools["evalve_loop_status"].description
        # sc-730: the status tells the coding agent that the `provisional` of the open Run decides nothing.
        self.assertIn("Provisional results are not final and decide nothing.", status)
        for words in (
            "Kitaru experiment id", "idle_deadline", "winner", "record a finished Run",
            "start the next Run", "best_experiment", "no_experiment_did_better", "worse_sessions",
            "result of each session",
        ):
            self.assertIn(words, status)

        self.assertIn("starts the Control Experiment", tools["evalve_loop_start"].description)
        self.assertIn("first Run of the Experiment", tools["evalve_loop_propose_experiment"].description)
        self.assertIn("failed Replays and the evaluator explanations", tools["evalve_loop_run_evidence"].description)

        for name, tool in tools.items():
            with self.subTest(tool=name):
                description = tool.description.lower().replace("failed_cases", "").replace("passing_cases", "").replace("worst case", "")
                for phrase in ("idle limit", "moves a running loop forward"):
                    self.assertNotIn(phrase, description)
                self.assertNotRegex(description, r"\bcases?\b")

    async def start_description(self) -> str:
        async with session(FakeBackend()) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        return tools["evalve_loop_start"].description

    async def test_the_start_description_tells_the_coding_agent_to_ask_for_a_rigor_and_recommend_medium(self):
        description = await self.start_description()
        for words in ("ask the Teammate for a Rigor", "recommend Medium", "Do not ask for `n`, `k` or a Target"):
            self.assertIn(words, description)

    async def test_the_start_description_gives_the_worst_case_from_the_n_and_k_that_preflight_resolved(self):
        description = await self.start_description()
        for words in ("`worst_case.runs`", "the `n` and `k` that Preflight resolved"):
            self.assertIn(words, description)

    async def test_the_start_description_says_to_report_the_rule_until_control_is_scored(self):
        self.assertIn("Target: Control + 75% of the shortfall from 100%", await self.start_description())

    async def test_the_start_description_says_to_report_an_absolute_target_at_once(self):
        self.assertIn("With an absolute `target`, report that Target at once", await self.start_description())

    async def test_the_start_description_and_the_share_parameter_say_how_the_backend_rounds_the_target(self):
        async with session(FakeBackend()) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        start = tools["evalve_loop_start"]
        share = start.inputSchema["properties"]["improvement_over_control"]["description"]
        for text in (start.description, share):
            self.assertIn("a Control mean of 0.625 with the default share of 0.75 gives a Target of 0.91", text)

        for text in (start.description, share, tools["evalve_loop_status"].description):
            self.assertIn("When a relative Target rounds to 1.00, candidate evaluation and Confirmation each require an actual score of 1.0.", text)

    async def test_the_start_parameters_say_that_n_k_and_target_override_the_rigor_and_the_rule(self):
        async with session(FakeBackend()) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        properties = tools["evalve_loop_start"].inputSchema["properties"]
        self.assertEqual(properties["rigor"]["anyOf"][0]["enum"], ["low", "medium", "high"])
        for words in ("k = 1", "the default, k = 2", "k = 3"):
            self.assertIn(words, properties["rigor"]["description"])
        for name in ("n", "k"):
            self.assertIn("Overrides the", properties[name]["description"])
        self.assertIn("overrides the rule; do not give it together with `improvement_over_control`",
                      properties["target"]["description"])
        self.assertIn("0.75 when neither this nor target is given", properties["improvement_over_control"]["description"])

    async def test_no_tool_text_says_the_target_defaults_to_100_percent(self):
        for tool, words in (await self.tool_texts()).items():
            with self.subTest(tool=tool):
                for phrase in ("defaults to 100%", "uses 1.0", "fixed target", "the fixed mean"):
                    self.assertNotIn(phrase, words)

    async def test_no_tool_text_calls_the_shortfall_a_gap(self):
        for tool, words in (await self.tool_texts()).items():
            with self.subTest(tool=tool):
                self.assertNotRegex(words, r"\bgap\b")

    async def tool_texts(self) -> dict[str, str]:
        async with session(FakeBackend()) as client:
            tools = (await client.list_tools()).tools
        return {tool.name: (tool.description + json.dumps(tool.inputSchema)).lower() for tool in tools}

    async def test_start_advertises_the_pre_start_baseline_check_to_the_coding_agent(self):
        async with session(FakeBackend()) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        start = tools["evalve_loop_start"]
        self.assertIn("call evalve_loop_baseline_preview once", start.description)
        preview = tools["evalve_loop_baseline_preview"].description
        self.assertIn("adapter code", preview)
        self.assertIn("both prompt and model overrides", preview)
        self.assertIn("ask the Teammate before starting", preview)
        properties = start.inputSchema["properties"]
        for selector in ("control_model", "control_prompt"):
            self.assertIn("intended call", properties[selector]["description"])
            self.assertNotIn(selector, start.inputSchema["required"])

    async def test_baseline_preview_reads_from_backend_without_starting_a_loop(self):
        baseline = {"agent_version": "agent@2", "candidates": []}
        fake = FakeBackend(answer(200, baseline))
        args = {"cohort_version_id": "cohort-1", "agent_version": "agent@2"}
        async with session(fake) as client:
            result = await client.call_tool("evalve_loop_baseline_preview", args)
        self.assertEqual(json.loads(text(result)), baseline)
        (request,) = fake.requests
        self.assertEqual((request.method, request.url.path), ("GET", "/evalve/v1/loops/baseline-preview"))
        self.assertEqual(dict(request.url.params), args)

    async def test_the_start_schema_gives_the_tool_policies_that_a_loop_permits(self):
        async with session(FakeBackend()) as client:
            tools = {tool.name: tool.inputSchema for tool in (await client.list_tools()).tools}
        models = tools["evalve_loop_start"]["$defs"]
        policy = models["ReplayPolicy"]["properties"]
        self.assertEqual(policy["type"]["description"], "`static` or `history`. A Loop refuses `passthrough` and `llm`.")
        self.assertEqual(
            policy["scope"]["description"],
            "Necessary for `history`, and it must be `baseline`: a Replay reads only the tool results of the "
            "session that it replays. A Loop refuses `cohort_version` and `agent`.",
        )
        self.assertEqual(
            policy["on_miss"]["description"],
            "What a `history` lookup does when no recorded result matches: `fail` or `error_result`. "
            "With `fail`, the Replay stops and the Run is incomplete. Two incomplete Runs in a row end "
            "the Control Experiment and the Loop; in a later Experiment they end that Experiment. "
            "With `error_result`, the agent gets a tool error and the Loop continues.",
        )
        self.assertEqual(
            models["ToolPolicy"]["properties"]["tools"]["description"],
            "The replay policy for one tool, by the name of the tool.",
        )

    async def test_start_sends_the_scope_of_a_tool_policy(self):
        fake = FakeBackend(answer(201))
        policy = {"default": {"type": "history", "scope": "baseline", "on_miss": "fail"}, "tools": {"write": {"type": "static"}}}
        async with session(fake) as client:
            await client.call_tool("evalve_loop_start", START | {"tool_policy": policy})
        self.assertEqual(json.loads(fake.requests[0].content)["tool_policy"], policy)

    async def test_the_key_is_in_no_log_and_in_no_result(self):
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        root = logging.getLogger()
        level = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        self.addCleanup(lambda: (root.removeHandler(handler), root.setLevel(level)))
        fake = FakeBackend(answer(201), answer(401, {"detail": "Sign in."}), answer(422, {"detail": "Bad."}), *[answer(503)] * 3)
        async with session(fake) as client:
            results = [await client.call_tool("evalve_loop_start", START)]
            for _ in range(3):
                results.append(await client.call_tool("evalve_loop_status", {"loop_id": "loop-1"}))
        self.assertIn("HTTP Request", stream.getvalue())
        self.assertNotIn(KEY, stream.getvalue())
        for result in results:
            self.assertNotIn(KEY, text(result))

    async def test_with_no_key_each_tool_returns_the_key_message_and_makes_no_call(self):
        calls = {
            "evalve_loop_start": START, "evalve_loop_status": {"loop_id": "loop-1"}, "evalve_loop_list": {},
            "evalve_loop_propose_experiment": {"loop_id": "loop-1", "experiment": 1, "change": "x", "model": "m"},
            "evalve_loop_cancel": {"loop_id": "loop-1"},
            "evalve_loop_run_evidence": {"loop_id": "loop-1", "experiment": 0, "run": 1},
        }
        for key in (None, ""):
            fake = FakeBackend()
            async with session(fake, key=key) as client:
                for name, arguments in calls.items():
                    with self.subTest(name=name, key=key):
                        self.assertIn("Set KITARU_API_KEY", text(await client.call_tool(name, arguments)))
            self.assertEqual(fake.requests, [])

    async def test_the_server_writes_no_file_in_the_project(self):
        home = os.getcwd()
        with tempfile.TemporaryDirectory() as project:
            os.chdir(project)
            self.addCleanup(os.chdir, home)
            fake = FakeBackend(answer(201), answer(503), answer())
            async with session(fake) as client:
                await client.call_tool("evalve_loop_start", START)
                await client.call_tool("evalve_loop_status", {"loop_id": "loop-1"})
            self.assertEqual(os.listdir(project), [])


if __name__ == "__main__":
    unittest.main()
