"""A deterministic router/tutor mock through the Loop API, real steps and fake Kitaru.

The mock adapter targets the tutor for both overrides. Its model responses are local,
so these tests exercise multi-agent traces without a provider key or network calls.
"""

import copy
import unittest

from fake_kitaru import AGENT_VERSION_ID, COHORT_VERSION_ID
import test_steps as steps


ROUTER_PROMPT = "Route the question to the right tutor."
TUTOR_PROMPT = "Teach the student using one worked example."
ROUTER_MODEL = "router-model"
TUTOR_MODEL = "tutor-model"


class RouterTutor:
    """A two-component mock whose adapter applies replay overrides to the tutor."""

    def __init__(self, router_prompt=ROUTER_PROMPT, router_model=ROUTER_MODEL,
                 tutor_prompt=TUTOR_PROMPT, tutor_model=TUTOR_MODEL):
        self.router_prompt, self.router_model = router_prompt, router_model
        self.tutor_prompt, self.tutor_model = tutor_prompt, tutor_model

    def replay(self, question, override=None):
        override = override or {}
        nodes = []

        def call(component, prompt, model, message, response):
            nodes.append({
                "id": component, "node_type": "llm_call",
                "inputs": {"instructions": prompt, "message": message},
                "outputs": response, "system_prompt_selector": "/instructions",
                "requested_model": model, "model": f"{model}-served-snapshot",
                "attributes": {"gen_ai.agent.name": component},
            })
            return response

        route = call("router", self.router_prompt, self.router_model, question, "math-tutor")
        call("tutor", override.get("system_prompt") or self.tutor_prompt,
             override.get("model") or self.tutor_model, {"route": route, "question": question},
             "Work through the example one step at a time.")
        return nodes


class MultiAgentBaselineTest(steps.StepsTest):
    def setUp(self):
        super().setUp()
        self.agent = RouterTutor()
        # A baseline must come from the trace, even when no environment variable names a model.
        self.kitaru.agent_versions[AGENT_VERSION_ID]["run_spec"]["env"].clear()

    def start_multi_agent(self, **selectors):
        return self.started(**({"control_prompt": None, "n": 1, "k": 1, "target": "0.9"} | selectors))

    def finish_multi_agent(self, outcome="fail"):
        self.finish(outcome)
        run = self.kitaru.runs[self.latest_run()]
        override = self.kitaru.experiments[run["experiment_id"]].get("override")
        for replay in self.kitaru.replays.values():
            if replay["experiment_run_id"] == run["id"] and replay["result_session_id"]:
                self.kitaru.session_nodes[replay["result_session_id"]] = self.agent.replay("What is 2 + 2?", override)

    def preview(self):
        for session_id in self.kitaru.members:
            self.kitaru.session_nodes[session_id] = self.agent.replay("What is 2 + 2?")
        return self.read_preview()

    def read_preview(self):
        response = self.api.get(f"{steps.LOOPS}/baseline-preview", headers=steps.OWNER,
                                params={"cohort_version_id": COHORT_VERSION_ID})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def assert_baseline(self, detail, prompt=TUTOR_PROMPT, model=TUTOR_MODEL):
        self.assertEqual(detail["status"], "running", detail)
        self.assertEqual(detail["next"]["action"], "needs_change")
        self.assertEqual((detail["setup"]["control_prompt"], detail["setup"]["control_model"]), (prompt, model))

    def assert_baseline_error(self, detail, reason):
        self.assertEqual((detail["status"], detail["outcome"], detail["next"]), ("failed", "error", None))
        self.assertIn(reason, detail["reason"])
        self.assertEqual(len(self.kitaru.experiments), 1)
        self.assertEqual(len(self.kitaru.runs), 1)

    def test_two_prompts_without_a_selection_end_the_loop_before_a_candidate(self):
        loop_id = self.start_multi_agent()
        self.finish_multi_agent()
        detail = self.status(loop_id)
        self.assert_baseline_error(detail, "The Control baseline is ambiguous.")
        for value in (ROUTER_PROMPT, ROUTER_MODEL, TUTOR_PROMPT, TUTOR_MODEL):
            self.assertIn(value, detail["reason"])

    def test_the_preview_selects_the_tutor_and_the_loop_verifies_that_pair(self):
        preview = self.preview()
        self.assertEqual((preview["cohort_size"], preview["sessions_with_pairs"]), (2, 2))
        self.assertEqual(len(preview["candidates"]), 2)
        tutor = next(candidate for candidate in preview["candidates"] if candidate["components"] == ["tutor"])
        self.assertEqual(tutor["selectors"], {"control_prompt": TUTOR_PROMPT})
        self.assertEqual(self.store.list_loops(None), [])
        self.assertTrue(all(request.method == "GET" for request in self.kitaru.requests))
        loop_id = self.start_multi_agent(**tutor["selectors"])
        self.finish_multi_agent()
        self.assert_baseline(self.status(loop_id))

    def test_a_model_selector_alone_can_select_the_tutor(self):
        loop_id = self.start_multi_agent(control_model=TUTOR_MODEL)
        self.finish_multi_agent()
        self.assert_baseline(self.status(loop_id))

    def test_two_prompts_on_the_same_model_need_only_the_prompt_selector(self):
        self.agent.router_model = TUTOR_MODEL
        tutor = next(candidate for candidate in self.preview()["candidates"] if candidate["components"] == ["tutor"])
        self.assertEqual(tutor["selectors"], {"control_prompt": TUTOR_PROMPT})
        loop_id = self.start_multi_agent(control_prompt=f" \n{TUTOR_PROMPT}\t ")
        self.finish_multi_agent()
        self.assert_baseline(self.status(loop_id))

    def test_a_later_handoff_can_recover_the_control_prompt_from_an_ended_loop(self):
        self.agent.router_model = TUTOR_MODEL
        earlier = self.start_multi_agent(control_prompt=TUTOR_PROMPT)
        self.finish_multi_agent("pass")
        response = self.api.get(f"{steps.LOOPS}/{earlier}", headers=steps.OWNER, params={"compact": True})
        self.assertEqual(response.status_code, 200, response.text)
        detail = response.json()
        self.assertEqual(detail["outcome"], "already_passing")
        self.assertIsNone(detail["setup"].get("control_prompt"))
        model = detail["setup"]["control_model"]
        candidates = [candidate for candidate in self.preview()["candidates"] if candidate["requested_model"] == model]
        self.assertEqual(len(candidates), 2)

        response = self.api.get(f"{steps.LOOPS}/{earlier}/experiments/0/prompt", headers=steps.OWNER)
        self.assertEqual(response.status_code, 200, response.text)
        control = response.json()
        self.assertEqual((control["model"], control["system_prompt"]), (TUTOR_MODEL, TUTOR_PROMPT))
        [candidate] = [row for row in candidates if row["system_prompt"] == control["system_prompt"]]

        later = self.start_multi_agent(name="Later handoff", key="later", **candidate["selectors"])
        self.finish_multi_agent("fail")
        self.assert_baseline(self.status(later))

    def test_a_shared_model_does_not_disambiguate_two_prompts(self):
        self.agent.router_model = TUTOR_MODEL
        loop_id = self.start_multi_agent(control_model=TUTOR_MODEL)
        self.finish_multi_agent()
        self.assert_baseline_error(self.status(loop_id), "The Control baseline is ambiguous.")

    def test_one_prompt_on_two_models_needs_only_the_model_selector(self):
        self.agent.router_prompt = TUTOR_PROMPT
        tutor = next(candidate for candidate in self.preview()["candidates"] if candidate["components"] == ["tutor"])
        self.assertEqual(tutor["selectors"], {"control_model": TUTOR_MODEL})
        loop_id = self.start_multi_agent(**tutor["selectors"])
        self.finish_multi_agent()
        self.assert_baseline(self.status(loop_id))

    def test_a_shared_prompt_does_not_disambiguate_two_models(self):
        self.agent.router_prompt = TUTOR_PROMPT
        loop_id = self.start_multi_agent(control_prompt=TUTOR_PROMPT)
        self.finish_multi_agent()
        self.assert_baseline_error(self.status(loop_id), "The Control baseline is ambiguous.")

    def test_both_selectors_are_needed_when_each_value_occurs_in_another_pair(self):
        self.agent.router_model = TUTOR_MODEL
        self.preview()

        def add_another_tutor_model(nodes):
            other = copy.deepcopy(nodes[1])
            other.update(id="tutor-retry", requested_model=ROUTER_MODEL)
            nodes.append(other)

        for nodes in self.kitaru.session_nodes.values():
            add_another_tutor_model(nodes)
        tutor = next(candidate for candidate in self.read_preview()["candidates"]
                     if (candidate["system_prompt"], candidate["requested_model"]) == (TUTOR_PROMPT, TUTOR_MODEL))
        self.assertEqual(tutor["selectors"], {"control_prompt": TUTOR_PROMPT, "control_model": TUTOR_MODEL})
        loop_id = self.start_multi_agent(**tutor["selectors"])
        self.finish_multi_agent()
        for replay in self.kitaru.replays.values():
            add_another_tutor_model(self.kitaru.session_nodes[replay["result_session_id"]])
        self.assert_baseline(self.status(loop_id))

    def test_ambiguity_in_an_earlier_control_run_is_not_hidden_by_the_last_run(self):
        loop_id = self.start_multi_agent(n=2, k=2)
        self.finish_multi_agent("pass")
        detail = self.status(loop_id)
        self.assertEqual(detail["next"]["action"], "collect")
        self.assertIsNone(detail["setup"]["control_prompt"])
        self.assertIsNone(detail["setup"]["control_model"])
        self.agent.router_prompt = ""
        self.finish_multi_agent("fail")
        detail = self.status(loop_id)
        self.assertEqual((detail["status"], detail["outcome"]), ("failed", "error"))
        self.assertIn("The Control baseline is ambiguous.", detail["reason"])
        self.assertIn(ROUTER_PROMPT, detail["reason"])
        self.assertIn(TUTOR_PROMPT, detail["reason"])
        self.assertEqual(len(self.kitaru.experiments), 1)

    def test_missing_earlier_traces_give_an_empty_preview_without_starting_a_loop(self):
        detail = self.read_preview()
        self.assertEqual((detail["sessions_with_pairs"], detail["candidates"]), (0, []))
        self.assertEqual(self.store.list_loops(None), [])
        self.assertTrue(all(request.method == "GET" for request in self.kitaru.requests))

    def test_a_prompt_and_model_from_separate_components_cannot_be_combined(self):
        loop_id = self.start_multi_agent(control_prompt=TUTOR_PROMPT, control_model=ROUTER_MODEL)
        self.finish_multi_agent()
        self.assert_baseline_error(self.status(loop_id), "No recorded Control pair matches the selection.")

    def test_the_served_model_cannot_replace_the_requested_model(self):
        loop_id = self.start_multi_agent(control_model=f"{TUTOR_MODEL}-served-snapshot")
        self.finish_multi_agent()
        self.assert_baseline_error(self.status(loop_id), "No recorded Control pair matches the selection.")

    def test_identical_pairs_in_two_components_need_no_selection(self):
        self.agent.router_prompt, self.agent.router_model = TUTOR_PROMPT, TUTOR_MODEL
        [candidate] = self.preview()["candidates"]
        self.assertEqual(candidate["components"], ["router", "tutor"])
        self.assertEqual(candidate["selectors"], {})
        loop_id = self.start_multi_agent()
        self.finish_multi_agent()
        self.assert_baseline(self.status(loop_id))

    def test_an_embedding_and_a_tool_call_do_not_make_a_single_chat_pair_ambiguous(self):
        loop_id = self.start_multi_agent()
        self.finish_multi_agent()
        for session_id, nodes in self.kitaru.session_nodes.items():
            tutor = nodes[1]
            self.kitaru.session_nodes[session_id] = [
                {"node_type": "llm_call", "requested_model": "embedding-model", "inputs": {"text": "query"}},
                tutor,
                {"node_type": "tool_call", "requested_model": "tool-model", "inputs": {"instructions": "Not a prompt"},
                 "system_prompt_selector": "/instructions"},
            ]
        self.assert_baseline(self.status(loop_id))

    def test_missing_recorded_prompts_are_not_supplied_by_the_selection(self):
        loop_id = self.start_multi_agent(control_prompt=TUTOR_PROMPT)
        self.finish_multi_agent()
        for nodes in self.kitaru.session_nodes.values():
            for node in nodes:
                node["inputs"]["instructions"] = " \n "
        self.assert_baseline_error(self.status(loop_id), "No Control Replay recorded a nonblank system prompt.")

    def test_pairs_from_different_replay_sessions_are_still_ambiguous(self):
        loop_id = self.start_multi_agent()
        self.finish_multi_agent()
        for index, nodes in enumerate(self.kitaru.session_nodes.values()):
            nodes[:] = [nodes[index % 2]]
        self.assert_baseline_error(self.status(loop_id), "The Control baseline is ambiguous.")

    def test_the_selection_is_checked_again_when_replays_differ_from_the_preview(self):
        tutor = next(candidate for candidate in self.preview()["candidates"] if candidate["components"] == ["tutor"])
        loop_id = self.start_multi_agent(**tutor["selectors"])
        self.agent.tutor_prompt = "A different prompt at replay time."
        self.finish_multi_agent()
        detail = self.status(loop_id)
        self.assert_baseline_error(detail, "No recorded Control pair matches the selection.")
        self.assertIn(self.agent.tutor_prompt, detail["reason"])

    def test_a_prompt_candidate_keeps_the_recorded_tutor_model_and_the_router(self):
        loop_id = self.start_multi_agent(control_prompt=TUTOR_PROMPT)
        self.finish_multi_agent()
        self.assert_baseline(self.status(loop_id))
        changed_prompt = "Teach with an example, then ask the student to explain it."
        response = self.propose(loop_id, {"experiment": 1, "change": "Ask for an explanation", "system_prompt": changed_prompt})
        self.assertEqual(response.status_code, 201, response.text)
        experiment = self.kitaru.experiments[response.json()["experiment_id"]]
        self.assertEqual(experiment["override"]["system_prompt"], changed_prompt)
        self.assertEqual(experiment["override"]["model"], TUTOR_MODEL)
        self.finish_multi_agent("pass")
        run_id = self.latest_run()
        for replay in self.kitaru.replays.values():
            if replay["experiment_run_id"] == run_id:
                router, tutor = self.kitaru.session_nodes[replay["result_session_id"]]
                self.assertEqual((router["inputs"]["instructions"], router["requested_model"]), (ROUTER_PROMPT, ROUTER_MODEL))
                self.assertEqual((tutor["inputs"]["instructions"], tutor["requested_model"]), (changed_prompt, TUTOR_MODEL))
        self.assertEqual(self.status(loop_id)["experiments"][1]["state"], "confirming")
        self.finish_multi_agent("pass")
        detail = self.status(loop_id)
        self.assertEqual((detail["status"], detail["outcome"]), ("completed", "passed"))
        self.assertEqual((detail["setup"]["control_prompt"], detail["setup"]["control_model"]), (TUTOR_PROMPT, TUTOR_MODEL))

    def test_a_model_candidate_replays_the_best_experiments_prompt(self):
        loop_id = self.start_multi_agent(control_prompt=TUTOR_PROMPT, n=2, k=1)
        self.finish_multi_agent()
        self.assertEqual(self.status(loop_id)["next"]["action"], "collect")
        self.finish_multi_agent()
        self.assert_baseline(self.status(loop_id))

        prompt = "Teach with an example, then ask the student to explain it."
        response = self.propose(loop_id, {"experiment": 1, "change": "Explain the example", "system_prompt": prompt})
        self.assertEqual(response.status_code, 201, response.text)
        self.finish_multi_agent("pass")
        self.assertEqual(self.status(loop_id)["next"]["action"], "collect")
        self.finish_multi_agent()
        detail = self.status(loop_id)
        self.assertEqual(detail["next"]["action"], "needs_change")
        self.assertGreater(float(detail["experiments"][1]["mean"]), float(detail["experiments"][0]["mean"]))

        response = self.propose(loop_id, {
            "experiment": 2, "change": "Try a larger tutor model", "model": "gpt-large", "estimate_usd": "0.20",
        })
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["base_experiment"], 1)
        experiment = self.kitaru.experiments[response.json()["experiment_id"]]
        self.assertEqual({key: experiment["override"][key] for key in ("system_prompt", "model")},
                         {"system_prompt": prompt, "model": "gpt-large"})
        self.finish_multi_agent("pass")
        nodes = [self.kitaru.session_nodes[replay["result_session_id"]] for replay in self.kitaru.replays.values()
                 if replay["experiment_run_id"] == self.latest_run()]
        self.assertEqual(len(nodes), 2)
        for router, tutor in nodes:
            self.assertEqual(router["requested_model"], ROUTER_MODEL)
            self.assertEqual((tutor["inputs"]["instructions"], tutor["requested_model"]), (prompt, "gpt-large"))

    def test_a_model_candidate_keeps_the_tutor_prompt_and_needs_a_new_estimate(self):
        loop_id = self.start_multi_agent(control_prompt=TUTOR_PROMPT)
        self.finish_multi_agent()
        self.assert_baseline(self.status(loop_id))
        change = {"experiment": 1, "change": "Try a larger tutor model", "model": "gpt-large"}
        response = self.propose(loop_id, change)
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn("Provide an estimate", response.json()["detail"])
        response = self.propose(loop_id, change | {"estimate_usd": "0.20"})
        self.assertEqual(response.status_code, 201, response.text)
        experiment = self.kitaru.experiments[response.json()["experiment_id"]]
        self.assertEqual(experiment["override"]["system_prompt"], TUTOR_PROMPT)
        self.assertEqual(experiment["override"]["model"], "gpt-large")
        self.finish_multi_agent("pass")
        for replay in self.kitaru.replays.values():
            if replay["experiment_run_id"] == self.latest_run():
                router, tutor = self.kitaru.session_nodes[replay["result_session_id"]]
                self.assertEqual(router["requested_model"], ROUTER_MODEL)
                self.assertEqual((tutor["inputs"]["instructions"], tutor["requested_model"]), (TUTOR_PROMPT, "gpt-large"))

    def test_a_prompt_candidate_cannot_repeat_the_resolved_tutor_prompt(self):
        loop_id = self.start_multi_agent(control_prompt=f" {TUTOR_PROMPT} ")
        self.finish_multi_agent()
        self.assert_baseline(self.status(loop_id))
        response = self.propose(loop_id, {"experiment": 1, "change": "No actual change", "system_prompt": f"\n{TUTOR_PROMPT} "})
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(len(self.kitaru.experiments), 1)

    def test_later_experiments_do_not_read_nodes_or_replace_the_control_pair(self):
        loop_id = self.start_multi_agent(control_prompt=TUTOR_PROMPT)
        self.finish_multi_agent()
        self.assert_baseline(self.status(loop_id))
        baseline = copy.deepcopy(self.stored(loop_id)["preflight"])
        response = self.propose(loop_id, {"experiment": 1, "change": "Explain the example", "system_prompt": "Explain the example."})
        self.assertEqual(response.status_code, 201, response.text)
        mark = len(self.kitaru.requests)
        self.finish_multi_agent("fail")
        self.status(loop_id)
        self.assertEqual(self.stored(loop_id)["preflight"], baseline)
        self.assertFalse(any(request.url.path.endswith("/nodes") for request in self.kitaru.requests[mark:]))


if __name__ == "__main__":
    unittest.main()
