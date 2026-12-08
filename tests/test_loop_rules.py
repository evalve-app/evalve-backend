"""The five cases of evalve-ui/tests/test_evalve_loop.py, run against the pure Loop rules.

The old tests ran the whole script against a fake Kitaru. These write down what happened
(the `experiments[].runs[].result` state) and check the decision. Two of the five cases expect
a different result than in `loop.py`, because of the rules decided in sc-327.
"""

import ast
import copy
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

from evalve_backend import loop_rules

CONTROL_MODEL = "control-model"


def config(**limits) -> dict:
    return {"n": 2, "k": 2, "max_experiments": 10, "budget_usd": "1.00", "target": "1.0"} | limits


MEMBERS = {"recorded-1": "Case 1", "recorded-2": "Case 2"}
EVALUATOR_SPECS = [
    {"evaluator": "policy", "version": 1, "version_id": "policy-v", "params": {}},
    {"evaluator": "tone", "version": 1, "version_id": "tone-v", "params": {}},
]


def new_state() -> dict:
    return {
        "loop_id": "loop-1", "control_model": CONTROL_MODEL, "budget_stop": None,
        "preflight": {"control_estimate_usd": "0.10", "members": MEMBERS, "evaluator_specs": EVALUATOR_SPECS},
        "experiments": [],
    }


PASSING = {"policy@1": True, "tone@1": True}
FAILING = {"policy@1": False, "tone@1": True}


def result(outcome: str, cost: str = "0.10", cost_incomplete: bool = False) -> dict:
    """The result of one Run: `pass` is a complete Run in which each session passed, `fail` a complete Run
    in which Case 2 failed, and `incomplete` a Run that decides nothing."""
    scored = {"outcome": "incomplete" if outcome == "incomplete" else "complete",
              "recorded_cost_usd": cost, "cost_incomplete": cost_incomplete}
    if outcome != "incomplete":
        passed = outcome == "pass"
        scored |= {"passed": 2 if passed else 1, "failed": 0 if passed else 1, "unscored": 0,
                   "verdicts": {"recorded-1": PASSING, "recorded-2": PASSING if passed else FAILING}}
    return scored


def add_run(state: dict, outcome: str | None, run_id: str | None = "run", **cost) -> dict:
    """Add one Run to the last Experiment (the Control Experiment when there is none).

    An outcome of None is a submission with no result yet.
    """
    if not state["experiments"]:
        state["experiments"].append({"number": 0, "override": {}, "change": "Unchanged control", "experiment_id": "exp-0",
                                     "runs": []})
    runs = state["experiments"][-1]["runs"]
    run = {
        "number": len(runs) + 1, "run_id": run_id, "estimated_cost_usd": "0.10",
        "result": result(outcome, **cost) if outcome else None,
    }
    runs.append(run)
    return run


def add_experiment(state: dict, override: dict, *outcomes: str) -> dict:
    """Start the next Experiment with a Run for each outcome."""
    number = len(state["experiments"])
    experiment = {"number": number, "override": override, "change": f"Change {number}", "experiment_id": f"exp-{number}",
                  "runs": []}
    state["experiments"].append(experiment)
    for outcome in outcomes:
        add_run(state, outcome)
    return experiment


class LoopRulesTest(unittest.TestCase):
    def test_rigor_run_counts_by_cohort_size(self):
        expected = {
            5: {"low": (3, 1), "medium": (5, 2), "high": (10, 3)},
            30: {"low": (2, 1), "medium": (4, 2), "high": (6, 3)},
            80: {"low": (2, 1), "medium": (3, 2), "high": (5, 3)},
        }
        for cohort_size, levels in expected.items():
            for rigor, counts in levels.items():
                with self.subTest(cohort_size=cohort_size, rigor=rigor):
                    n, k = loop_rules.rigor_runs(rigor, cohort_size)
                    self.assertEqual((n, k), counts)
                    self.assertLessEqual(k, n)

    def next_action(self, cfg: dict, state: dict, outcome: str | None) -> dict:
        add_run(state, outcome)
        return loop_rules.decide(cfg, state)

    def test_a_session_that_fails_in_run_1_does_not_end_the_control_experiment(self):
        cfg, state = config(target="0.9"), new_state()
        self.assertEqual(loop_rules.decide(cfg, state)["action"], "start_control")
        self.assertEqual(self.next_action(cfg, state, "fail")["action"], "replay")
        step = self.next_action(cfg, state, "fail")
        self.assertEqual((step["action"], step["experiment"]), ("needs_change", 1))

    def test_an_incomplete_run_is_retried_and_does_not_count_toward_the_n_runs(self):
        cfg, state = config(), new_state()
        self.assertEqual(self.next_action(cfg, state, "pass")["action"], "replay")
        self.assertEqual(self.next_action(cfg, state, "incomplete")["action"], "retry")
        step = self.next_action(cfg, state, "pass")
        self.assertEqual((step["action"], step["experiment"]), ("stop_success", 0))

    def test_an_unclaimed_incomplete_run_uses_no_budget_and_is_retried(self):
        state = new_state()
        run = add_run(state, "incomplete", cost="0", cost_incomplete=True)
        run["result"]["claimed_agent_tasks"] = 0
        self.assertEqual(loop_rules.accounted_spend(state), (Decimal("0"), Decimal("0")))
        self.assertEqual(loop_rules.decide(config(max_experiments=1), state)["action"], "retry")
        run = add_run(state, "incomplete", cost="0", cost_incomplete=True)
        run["result"]["claimed_agent_tasks"] = 0
        self.assertEqual(loop_rules.decide(config(), state)["action"], "stop_incomplete")

    def test_claimed_unknown_or_invalid_claim_counts_are_charged_conservatively(self):
        for claimed in (1, None, False, "0", -1):
            with self.subTest(claimed=claimed):
                state = new_state()
                run = add_run(state, "incomplete", cost="0.01", cost_incomplete=False)
                run["result"]["claimed_agent_tasks"] = claimed
                self.assertEqual(loop_rules.accounted_spend(state), (Decimal("0.01"), Decimal("0.10")))

    def test_budget_and_next_run_estimate_fall_back_to_the_recorded_cost_of_an_old_run(self):
        state = new_state()
        add_run(state, "pass", cost="0.25")
        self.assertEqual(loop_rules.accounted_spend(state), (Decimal("0.25"), Decimal("0.25")))
        self.assertEqual(loop_rules.estimate_run(state, {}), Decimal("0.25"))

    def test_budget_and_next_run_estimate_use_total_cost_when_available(self):
        state = new_state()
        run = add_run(state, "pass", cost="0.08")
        run["result"]["cost_usd"] = "0.25"
        self.assertEqual(loop_rules.accounted_spend(state), (Decimal("0.08"), Decimal("0.25")))
        self.assertEqual(loop_rules.estimate_run(state, {}), Decimal("0.25"))

    def test_budget_blocks_next_submission_using_estimated_missing_cost(self):
        cfg, state = config(budget_usd="0.19"), new_state()
        add_run(state, "incomplete", cost="0", cost_incomplete=True)
        step = loop_rules.decide(cfg, state)
        self.assertEqual((step["action"], step["accounted_cost_usd"]), ("retry", "0.10"))

        estimate = loop_rules.estimate_run(state, {})
        self.assertEqual(estimate, Decimal("0.10"))
        plan = loop_rules.plan_submission(cfg, state, step, estimate)
        self.assertIn("budget", plan["budget_stop"])

        # The caller saves the reason. Deciding again keeps stopping and submits nothing.
        state["budget_stop"] = plan["budget_stop"]
        for _ in range(2):
            self.assertEqual(loop_rules.decide(cfg, state)["action"], "stop_budget")
        self.assertEqual(len(state["experiments"][0]["runs"]), 1)

    def test_the_control_does_not_count_for_the_experiment_limit(self):
        cfg, state = config(max_experiments=1, target="0.9"), new_state()
        add_run(state, "fail")
        self.assertEqual(self.next_action(cfg, state, "fail")["action"], "needs_change")
        add_experiment(state, {"model": "model-b"}, "pass")
        self.assertEqual(loop_rules.decide(cfg, state)["action"], "replay")
        add_run(state, "fail")
        step = loop_rules.decide(cfg, state)
        self.assertEqual((step["action"], step["reason"]), ("stop_attempt_cap", "The limit on Experiments was reached."))

    def test_interrupted_submission_resumes_with_the_same_run(self):
        cfg, state = config(), new_state()
        run = add_run(state, None, run_id=None)
        self.assertEqual(loop_rules.decide(cfg, state)["action"], "resume_start")

        run["run_id"] = "run-1"
        step = loop_rules.decide(cfg, state)
        self.assertEqual((step["action"], step["run_id"], step["runs"]), ("collect", "run-1", 1))


COHORT_VERSION = "00000000-0000-4000-8000-000000000001"


def form(**changes) -> dict:
    return {
        "name": "Test loop", "server_url": "https://kitaru.example.test/", "cohort_version_id": COHORT_VERSION,
        "evaluators": [{"ref": "policy@1"}], "allowed_changes": ["system_prompt"],
        "tool_policy": {"default": {"type": "history", "scope": "baseline", "on_miss": "fail"}},
        "n": 2, "k": 2, "max_experiments": 10, "budget_usd": "1.00",
    } | changes


class ValidateConfigTest(unittest.TestCase):
    def test_a_valid_form_is_normalized_without_changing_the_input(self):
        original = form(budget_usd=1.5, cohort_version_id=COHORT_VERSION.upper())
        before = copy.deepcopy(original)
        cfg = loop_rules.validate_config(original)
        self.assertEqual(original, before)
        self.assertEqual(cfg["budget_usd"], "1.5")
        self.assertEqual(cfg["cohort_version_id"], COHORT_VERSION)
        self.assertEqual(cfg["server_url"], "https://kitaru.example.test")
        self.assertEqual((cfg["allowed_models"], cfg["tool_policy"]["tools"]), ([], {}))

    def test_a_missing_field_is_named(self):
        bad = form()
        del bad["budget_usd"]
        with self.assertRaisesRegex(loop_rules.ConfigError, "budget_usd"):
            loop_rules.validate_config(bad)

    def test_bad_settings_are_refused(self):
        cases = {
            "name": form(name="!!!"),
            "cohort": form(cohort_version_id="not-a-uuid"),
            "server": form(server_url="https://user:pass@kitaru"),
            "k exceeds n": form(n=1, k=2),
            "n is not an integer": form(n=True),
            "zero budget": form(budget_usd="0"),
            "negative budget": form(budget_usd="-1"),
            "budget is not a number": form(budget_usd="lots"),
            "no allowed change": form(allowed_changes=[]),
            "unknown change": form(allowed_changes=["temperature"]),
            "model change without models": form(allowed_changes=["model"]),
            "blank model": form(allowed_changes=["model"], allowed_models=[" "]),
            "no evaluators": form(evaluators=[]),
            "evaluator without a version": form(evaluators=[{"ref": "policy"}]),
            "repeated evaluator": form(evaluators=[{"ref": "policy@1"}, {"ref": "policy@1"}]),
            "no tool policy default": form(tool_policy={}),
            "tool policy without a type": form(tool_policy={"default": {}}),
            "blank control model": form(control_model=" "),
            "bad agent version": form(agent_version="agent"),
        }
        for label, bad in cases.items():
            with self.subTest(label):
                with self.assertRaises(loop_rules.ConfigError):
                    loop_rules.validate_config(bad)


class ResolveCandidateTest(unittest.TestCase):
    def setUp(self):
        self.cfg = config(allowed_changes=["system_prompt", "model"], allowed_models=["model-b", "model-c"])
        self.state = new_state() | {"control_prompt": "Be brief."}
        add_run(self.state, "fail")
        add_run(self.state, "fail")

    def resolve(self, edit):
        return loop_rules.resolve_candidate(self.cfg, self.state, edit, "Try something", None)

    def test_a_model_edit_inherits_the_earliest_winning_prompt(self):
        add_experiment(self.state, {"system_prompt": " Be kind. ", "model": CONTROL_MODEL}, "pass", "pass")
        add_experiment(self.state, {"system_prompt": "Be clear.", "model": CONTROL_MODEL}, "pass", "pass")
        candidate = self.resolve({"model": "model-b"})
        self.assertEqual(candidate["base_experiment"], 1)
        self.assertEqual(candidate["override"], {"system_prompt": " Be kind. ", "model": "model-b"})

    def test_control_stays_the_base_when_no_complete_experiment_beats_it(self):
        add_experiment(self.state, {"system_prompt": "Be kind."}, "pass")
        add_experiment(self.state, {"system_prompt": "Be clear."}, "fail", "fail")
        candidate = self.resolve({"model": "model-b"})
        self.assertEqual(candidate["base_experiment"], 0)
        self.assertEqual(candidate["override"], {"system_prompt": "Be brief.", "model": "model-b"})

    def test_base_selection_includes_complete_confirmation_runs(self):
        add_experiment(self.state, {"system_prompt": "Be kind."}, "pass", "pass", "fail", "fail")
        add_experiment(self.state, {"system_prompt": "Be clear."}, "pass", "pass", "fail", "pass")
        candidate = self.resolve({"model": "model-b"})
        self.assertEqual(candidate["base_experiment"], 2)
        self.assertEqual(candidate["override"], {"system_prompt": "Be clear.", "model": "model-b"})

    def test_duplicate_comparison_uses_the_model_and_trimmed_prompt(self):
        add_experiment(self.state, {"system_prompt": "Be kind.", "model": "model-b"}, "fail", "fail")
        with self.assertRaisesRegex(loop_rules.CandidateError, "match the Control"):
            self.resolve({"system_prompt": " Be brief. "})
        candidate = self.resolve({"system_prompt": " Be kind. "})
        self.assertEqual(candidate["override"], {"system_prompt": " Be kind. ", "model": CONTROL_MODEL})
        add_experiment(self.state, {"model": "model-b"}, "pass", "pass")
        with self.assertRaisesRegex(loop_rules.CandidateError, "already been tried"):
            self.resolve({"system_prompt": " Be kind. "})


class ValidateCandidateTest(unittest.TestCase):
    def setUp(self):
        self.cfg = loop_rules.validate_config(form(allowed_changes=["system_prompt", "model"], allowed_models=["model-b", "model-c"]))
        self.state = new_state() | {"control_prompt": "Be brief."}
        add_run(self.state, "fail")

    def refused(self, override, change="Try something", control_model=None, cfg=None):
        with self.assertRaises(loop_rules.CandidateError):
            loop_rules.validate_candidate(cfg or self.cfg, self.state, override, change, control_model)

    def test_a_new_prompt_is_accepted(self):
        plan = loop_rules.validate_candidate(self.cfg, self.state, {"system_prompt": "Be kind."}, " Kinder tone ", None)
        self.assertEqual(plan, {"override": {"system_prompt": "Be kind."}, "change": "Kinder tone", "control_model": CONTROL_MODEL})

    def test_a_new_allowed_model_is_accepted(self):
        plan = loop_rules.validate_candidate(self.cfg, self.state, {"model": "model-b"}, "Bigger model", None)
        self.assertEqual((plan["override"], plan["control_model"]), ({"model": "model-b"}, CONTROL_MODEL))

    def test_the_inherited_model_is_pinned_the_first_time_it_is_supplied(self):
        self.state["control_model"] = None
        plan = loop_rules.validate_candidate(self.cfg, self.state, {"model": "model-b"}, "Bigger model", "model-a")
        self.assertEqual(plan["control_model"], "model-a")
        self.refused({"model": "model-b"})
        self.refused({"model": "model-b"}, control_model=" ")

    def test_a_repeated_override_is_refused(self):
        self.state["experiments"].append({"number": 1, "override": {"model": "model-b"}, "change": "x", "runs": []})
        self.state["experiments"].append({"number": 2, "override": {"system_prompt": "Be kind."}, "change": "y", "runs": []})
        self.refused({"model": "model-b"})
        self.refused({"system_prompt": "Be kind."})
        loop_rules.validate_candidate(self.cfg, self.state, {"model": "model-c"}, "Another model", None)

    def test_a_model_that_is_not_allowed_is_refused(self):
        self.refused({"model": "model-z"})
        self.refused({"model": "model-b"}, cfg=loop_rules.validate_config(form()))

    def test_the_control_model_is_refused(self):
        self.cfg["allowed_models"].append(CONTROL_MODEL)
        self.refused({"model": CONTROL_MODEL})

    def test_a_pinned_control_model_cannot_be_replaced(self):
        self.refused({"model": "model-b"}, control_model="other-model")

    def test_a_prompt_that_does_not_change_the_control_prompt_is_refused(self):
        self.refused({"system_prompt": "Be brief."})
        self.refused({"system_prompt": "  "})

    def test_prompt_changes_must_be_allowed_and_take_no_control_model(self):
        self.refused({"system_prompt": "Be kind."}, cfg=loop_rules.validate_config(form(allowed_changes=["model"], allowed_models=["model-b"])))
        self.refused({"system_prompt": "Be kind."}, control_model=CONTROL_MODEL)

    def test_a_value_of_the_wrong_type_is_refused_as_a_candidate_error(self):
        # A caller catches CandidateError. A value that is not text must not raise a different error.
        for prompt in (None, 5, ["Be kind."]):
            with self.subTest(prompt=prompt):
                self.refused({"system_prompt": prompt})
        for override in (None, ["model"], "model"):
            with self.subTest(override=override):
                self.refused(override)
        for model in (None, 5, ["model-b"]):
            with self.subTest(model=model):
                self.refused({"model": model})
        self.state["control_model"] = None
        self.refused({"model": "model-b"}, control_model=5)
        self.refused({"system_prompt": "Be kind."}, change=None)

    def test_a_change_summary_and_exactly_one_override_are_required(self):
        self.refused({"system_prompt": "Be kind."}, change=" ")
        self.refused({})
        self.refused({"model": "model-b", "system_prompt": "Be kind."})


class ScoreRunTest(unittest.TestCase):
    """A cohort of two sessions, scored by two evaluators. The Run is the first Run of the Control Experiment."""

    def setUp(self):
        members = {"recorded-1": "Case 1", "recorded-2": "Case 2"}
        evaluators = [
            {"version_id": "policy-v", "evaluator": "policy", "version": 1, "params": {}},
            {"version_id": "tone-v", "evaluator": "tone", "version": 2, "params": {"strict": True}},
        ]
        self.state = {
            "members": members, "evaluators": evaluators,
            "preflight": {"members": members, "evaluator_specs": evaluators},
            "experiments": [{"number": 0, "runs": [{"number": 1, "result": None}]}],
        }
        self.run = {"id": "run-1", "status": "completed"}
        self.replays = [
            {"id": f"replay-{n}", "baseline_session_id": f"recorded-{n}", "result_session_id": f"result-{n}", "status": "completed"}
            for n in (1, 2)
        ]
        self.sessions = {f"result-{n}": {"status": "completed", "cost": "0.10"} for n in (1, 2)}
        self.evaluations = [self.verdict(n, e, True) for n in (1, 2) for e in ("policy", "tone")]

    def verdict(self, n, evaluator, passed):
        params = {"policy": {}, "tone": {"strict": True}}[evaluator]
        return {"id": f"{evaluator}-{n}", "session_id": f"result-{n}", "evaluator_version_id": f"{evaluator}-v",
                "evaluator_params": params, "passed": passed}

    def score(self):
        return loop_rules.score_run(self.state, self.run, self.replays, self.evaluations, self.sessions)

    def test_a_run_in_which_each_session_passes_each_evaluator_is_complete_with_2_of_2_passed(self):
        scored = self.score()
        self.assertEqual((scored["outcome"], scored["passed"], scored["failed"], scored["unscored"]), ("complete", 2, 0, 0))
        self.assertEqual((scored["recorded_cost_usd"], scored["cost_incomplete"]), ("0.20", False))
        self.assertEqual([row["case"] for row in scored["rows"]], ["Case 1", "Case 2"])

    def test_the_result_keeps_the_cost_of_each_session(self):
        self.sessions["result-2"]["cost"] = None
        self.assertEqual(self.score()["costs"], {"recorded-1": "0.10", "recorded-2": None})

    def test_judge_cost_is_in_accounted_spend(self):
        result = loop_rules.score_run(
            self.state, self.run, self.replays, self.evaluations, self.sessions,
            judge_estimate=Decimal("0.03"), unknown_judges=["tone@2"],
        )
        self.assertEqual(result["judge_estimate_usd"], "0.03")
        self.assertEqual(result["judge_cost_unknown"], ["tone@2"])
        self.state["experiments"][0]["runs"][0]["result"] = result
        self.assertEqual(loop_rules.accounted_spend(self.state), (Decimal("0.20"), Decimal("0.23")))

    def test_the_cost_of_a_session_adds_up_each_of_its_replays(self):
        self.replays.append({"id": "replay-3", "baseline_session_id": "recorded-1", "result_session_id": "result-3",
                             "status": "completed"})
        self.sessions["result-3"] = {"status": "completed", "cost": "0.30"}
        scored = self.score()
        self.assertEqual((scored["recorded_cost_usd"], scored["costs"]),
                         ("0.50", {"recorded-1": "0.40", "recorded-2": "0.10"}))

    def test_a_session_with_two_replays_in_one_run_is_unscored_once(self):
        self.evaluations[0] = self.verdict(1, "policy", False)
        self.replays.append({"id": "replay-3", "baseline_session_id": "recorded-1", "result_session_id": "result-3",
                             "status": "completed"})
        self.sessions["result-3"] = {"status": "completed", "cost": "0.30"}
        self.evaluations += [self.verdict(3, "policy", True), self.verdict(3, "tone", True)]
        scored = self.score()
        self.assertEqual((scored["outcome"], scored["passed"], scored["failed"], scored["unscored"]),
                         ("incomplete", 1, 0, 1))
        self.assertEqual(scored["unscored_session_ids"], ["recorded-1"])

    def test_the_result_lists_each_session_that_the_run_could_not_score(self):
        self.replays[1] |= {"status": "failed", "result_session_id": None}
        self.assertEqual(self.score()["unscored_session_ids"], ["recorded-2"])
        del self.replays[1]
        self.assertEqual(self.score()["unscored_session_ids"], ["recorded-2"])

    def test_one_failed_verdict_fails_its_session_and_the_run_is_still_complete(self):
        self.evaluations[3] = self.verdict(2, "tone", False)
        scored = self.score()
        self.assertEqual((scored["outcome"], scored["passed"], scored["failed"]), ("complete", 1, 1))
        self.assertEqual(scored["rows"][1]["evaluations"]["tone@2"]["passed"], False)

    def test_one_failed_result_among_passing_results_of_one_evaluator_is_a_fail(self):
        self.evaluations.insert(2, self.verdict(2, "policy", False) | {"id": "policy-2-second", "explanation": "Leaked."})
        scored = self.score()
        self.assertEqual((scored["outcome"], scored["passed"], scored["failed"]), ("complete", 1, 1))
        evaluation = scored["rows"][1]["evaluations"]["policy@1"]
        self.assertEqual((evaluation["id"], evaluation["passed"], evaluation["explanation"]),
                         ("policy-2-second", False, "Leaked."))

    def test_a_result_with_no_verdict_among_results_with_a_verdict_is_ignored(self):
        self.evaluations.append(self.verdict(2, "policy", None) | {"id": "policy-2-second"})
        scored = self.score()
        self.assertEqual((scored["outcome"], scored["passed"]), ("complete", 2))
        self.assertEqual(scored["rows"][1]["evaluations"]["policy@1"]["passed"], True)

    def score_in_experiment_1(self, control_outcome="complete", **control_n_a):
        """Score the Run as the first Run of Experiment 1, after one Control Run with these N/A."""
        n_a = {f"recorded-{n[-1]}": refs for n, refs in control_n_a.items()}
        self.state["experiments"] = [
            {"number": 0, "runs": [{"number": 1, "result": {"outcome": control_outcome, "n_a": n_a}}]},
            {"number": 1, "runs": [{"number": 1, "result": None}]},
        ]
        return self.score()

    def test_after_an_n_a_in_the_control_experiment_that_result_does_not_count_in_a_later_run(self):
        self.evaluations[0] = self.verdict(1, "policy", False)
        scored = self.score_in_experiment_1(session_1=["policy@1"])
        self.assertEqual((scored["outcome"], scored["passed"], scored["failed"]), ("complete", 2, 0))
        self.assertEqual(scored["rows"][0]["evaluations"]["policy@1"]["counts"], False)
        self.assertEqual(scored["rows"][1]["evaluations"]["policy@1"]["counts"], True)

    def test_an_incomplete_control_run_does_not_decide_where_an_evaluator_applies(self):
        self.evaluations[0] = self.verdict(1, "policy", False)
        scored = self.score_in_experiment_1("incomplete", session_1=["policy@1"])
        self.assertEqual((scored["outcome"], scored["rows"][0]["evaluations"]["policy@1"]["counts"]), ("complete", True))

    def test_after_the_control_experiment_an_n_a_from_an_evaluator_that_applies_is_a_fail(self):
        self.evaluations[0] = self.verdict(1, "policy", None)
        scored = self.score_in_experiment_1()
        self.assertEqual((scored["outcome"], scored["failed"], scored["rows"][0]["passed"]), ("complete", 1, False))
        self.assertEqual(scored["rows"][0]["evaluations"]["policy@1"],
                         {"id": "policy-1", "passed": None, "explanation": None, "n_a": True, "counts": True})

    def test_a_session_to_which_no_evaluator_applies_is_neither_passed_nor_failed(self):
        self.evaluations[0] = self.verdict(1, "policy", False)
        self.evaluations[1] = self.verdict(1, "tone", False)
        scored = self.score_in_experiment_1(session_1=["policy@1", "tone@2"])
        self.assertEqual((scored["outcome"], scored["passed"], scored["failed"], scored["unscored"]), ("complete", 1, 0, 0))
        self.assertEqual((scored["rows"][0]["passed"], scored["rows"][0]["counts"]), (None, False))

    def test_a_missing_result_is_not_an_n_a_and_makes_the_run_incomplete(self):
        del self.evaluations[3]
        scored = self.score()
        self.assertEqual((scored["outcome"], scored["unscored"], scored["n_a"]), ("incomplete", 1, {}))

    def test_the_reason_of_a_missing_result_names_the_first_session_and_evaluator_and_counts_the_others(self):
        del self.evaluations[3]
        self.assertEqual(self.score()["run_error"],
                         "The evaluation of `tone@2` for the session `Case 2` is missing after an error.")
        del self.evaluations[0]
        self.assertEqual(self.score()["run_error"],
                         "The evaluation of `policy@1` for the session `Case 1` is missing after an error, "
                         "and 1 more evaluation is missing.")

    def test_a_verdict_from_other_evaluator_params_does_not_count(self):
        self.evaluations[3] = self.verdict(2, "tone", True) | {"evaluator_params": {"strict": False}}
        self.assertEqual(self.score()["outcome"], "incomplete")

    def test_an_n_a_in_the_control_experiment_does_not_count(self):
        self.evaluations[0] = self.verdict(1, "policy", None)
        scored = self.score()
        self.assertEqual((scored["outcome"], scored["passed"], scored["unscored"]), ("complete", 2, 0))
        self.assertEqual(scored["rows"][0]["evaluations"]["policy@1"],
                         {"id": "policy-1", "passed": None, "explanation": None, "n_a": True, "counts": False})
        self.assertEqual(scored["n_a"], {"recorded-1": ["policy@1"]})

    def test_a_session_with_an_n_a_from_one_evaluator_still_fails_through_the_other(self):
        self.evaluations[0] = self.verdict(1, "policy", None)
        self.evaluations[1] = self.verdict(1, "tone", False)
        scored = self.score()
        self.assertEqual((scored["outcome"], scored["failed"], scored["rows"][0]["passed"]), ("complete", 1, False))
        self.assertEqual(scored["rows"][0]["evaluations"]["tone@2"]["counts"], True)

    def test_a_run_that_did_not_complete_is_incomplete(self):
        self.run = {"id": "run-1", "status": "failed", "error": "boom"}
        scored = self.score()
        self.assertEqual((scored["outcome"], scored["run_error"]), ("incomplete", "boom"))

    def test_a_cohort_session_with_no_replay_is_reported_missing(self):
        del self.replays[1]
        scored = self.score()
        self.assertEqual((scored["outcome"], scored["missing_session_ids"], scored["unscored"]), ("incomplete", ["recorded-2"], 1))

    def test_two_replays_of_one_session_do_not_cover_the_cohort(self):
        self.replays[1]["baseline_session_id"] = "recorded-1"
        scored = self.score()
        self.assertEqual((scored["outcome"], scored["missing_session_ids"]), ("incomplete", ["recorded-2"]))

    def test_a_replay_or_session_that_errored_is_incomplete(self):
        self.sessions["result-1"] = {"status": "completed", "cost": "0.10", "error": "crashed"}
        scored = self.score()
        self.assertEqual((scored["outcome"], scored["rows"][0]["passed"]), ("incomplete", None))
        self.sessions["result-1"] = {"status": "completed", "cost": "0.10"}
        self.replays[0]["status"] = "failed"
        self.assertEqual(self.score()["outcome"], "incomplete")

    def test_a_missing_cost_is_flagged_and_left_out_of_the_recorded_total(self):
        self.sessions["result-2"]["cost"] = None
        scored = self.score()
        self.assertEqual((scored["outcome"], scored["recorded_cost_usd"], scored["cost_incomplete"]), ("complete", "0.10", True))


class LoopFixture(unittest.TestCase):
    """A Loop in Experiment 1: a Control Run in which Case 2 failed, then a Run in which each session passed
    and a Run that is not submitted yet."""

    def setUp(self):
        self.cfg = loop_rules.validate_config(form(allowed_changes=["system_prompt", "model"], allowed_models=["model-b"]))
        self.state = new_state() | {
            "requested_by": "account-1",
            "preflight": {"control_estimate_usd": "0.10", "agent_version_id": "agent-version", "evaluators": ["policy@1"],
                          "members": MEMBERS, "evaluator_specs": EVALUATOR_SPECS[:1]},
        }
        self.state["experiments"] = [
            {"number": 0, "override": {}, "change": "Unchanged control", "experiment_id": "exp-0", "runs": [
                {"number": 1, "run_id": "run-1", "estimated_cost_usd": "0.10", "result": result("fail")},
            ]},
            {"number": 1, "override": {"model": "model-b"}, "change": "Bigger model", "experiment_id": "exp-1", "runs": [
                {"number": 1, "run_id": "run-2", "estimated_cost_usd": "0.10", "result": result("pass")},
                {"number": 2, "run_id": None, "estimated_cost_usd": "0.10", "result": None},
            ]},
        ]


class DescriptionTest(LoopFixture):
    def test_the_description_is_one_line_with_the_number_and_the_change(self):
        self.assertEqual(loop_rules.description(self.cfg, self.state["experiments"][0]), "Round 0: Unchanged control")
        self.assertEqual(loop_rules.description(self.cfg, self.state["experiments"][1]), "Round 1: Bigger model")

    def test_the_change_and_hypothesis_stay_on_one_line(self):
        self.state["experiments"][1]["change"] = "Bigger model\nfor the hard cases"
        self.cfg["hypothesis"] = "Larger models\nfollow the policy"
        self.assertEqual(loop_rules.description(self.cfg, self.state["experiments"][1]),
                         "Round 1: Bigger model for the hard cases Hypothesis: Larger models follow the policy")


class NeedsChangeTest(unittest.TestCase):
    def test_a_session_that_fails_in_run_1_does_not_end_a_later_experiment(self):
        cfg, state = config(target="0.9"), new_state()
        add_run(state, "fail")
        add_experiment(state, {"model": "model-b"}, "fail")
        self.assertEqual(loop_rules.decide(cfg, state)["action"], "replay")
        add_run(state, "pass")
        step = loop_rules.decide(cfg, state)
        self.assertEqual((step["action"], step["experiment"]), ("needs_change", 2))

    def test_an_experiment_whose_mean_reaches_the_target_on_both_sets_of_runs_passes(self):
        cfg, state = config(target="0.9"), new_state()
        add_run(state, "fail")
        add_experiment(state, {"model": "model-b"}, "pass", "pass", "pass", "pass")
        step = loop_rules.decide(cfg, state)
        self.assertEqual((step["action"], step["experiment"]), ("stop_success", 1))

    def test_an_experiment_below_the_target_asks_for_the_next_change(self):
        # Case 2 passes 1 of 2 Runs: its pass^2 is 0, so the mean is 0.5.
        cfg, state = config(target="0.9"), new_state()
        add_run(state, "fail")
        add_experiment(state, {"model": "model-b"}, "pass", "fail")
        step = loop_rules.decide(cfg, state)
        self.assertEqual((step["action"], step["experiment"]), ("needs_change", 2))

    def test_an_incomplete_run_is_retried_and_a_complete_run_is_replayed(self):
        cfg, state = config(), new_state()
        add_experiment(state, {}, "pass")
        self.assertEqual(loop_rules.decide(cfg, state)["action"], "replay")
        add_run(state, "incomplete")
        self.assertEqual(loop_rules.decide(cfg, state)["action"], "retry")

    def test_an_experiment_with_no_run_yet_gets_its_first_run(self):
        cfg, state = config(), new_state()
        add_run(state, "fail")
        add_experiment(state, {"model": "model-b"})
        step = loop_rules.decide(cfg, state)
        self.assertEqual((step["action"], step["experiment"], step["runs"]), ("replay", 1, 1))
        self.assertNotIn("green_streak", step)

    def test_a_control_experiment_with_no_run_yet_is_started(self):
        cfg, state = config(), new_state()
        add_experiment(state, {})
        step = loop_rules.decide(cfg, state)
        self.assertEqual((step["action"], step["experiment"]), ("start_control", 0))

    def test_the_experiment_limit_is_checked_before_another_change_is_asked_for(self):
        cfg, state = config(max_experiments=1, target="0.9"), new_state()
        add_run(state, "fail")
        add_experiment(state, {"model": "model-b"}, "fail", "fail")
        self.assertEqual(loop_rules.decide(cfg, state)["action"], "stop_attempt_cap")

    def test_the_budget_is_checked_before_a_change_is_asked_for(self):
        cfg, state = config(budget_usd="0.10"), new_state()
        add_run(state, "fail")
        self.assertEqual(loop_rules.decide(cfg, state)["action"], "stop_budget")


class WhereAnEvaluatorAppliesTest(unittest.TestCase):
    """Two evaluators, `policy@1` and `tone@1`, on a cohort of two sessions."""

    def control_run(self, outcome: str, **n_a) -> dict:
        state = new_state()
        add_run(state, outcome)["result"]["n_a"] = {f"recorded-{n[-1]}": refs for n, refs in n_a.items()}
        return state

    def test_a_loop_in_which_no_evaluator_applies_to_any_session_ends_with_an_error(self):
        state = self.control_run("complete", session_1=["policy@1", "tone@1"], session_2=["tone@1", "policy@1"])
        step = loop_rules.decide(config(), state)
        self.assertEqual((step["action"], step["reason"]), (
            "stop_no_evaluator",
            "No evaluator applies to any session of the cohort. In the Runs of the Control Experiment, "
            "each evaluator gave an N/A for each session.",
        ))
        self.assertEqual(loop_rules.end_state("stop_no_evaluator"), {"status": "failed", "outcome": "error"})

    def test_a_loop_goes_on_while_one_evaluator_applies_to_one_session(self):
        state = self.control_run("complete", session_1=["policy@1", "tone@1"], session_2=["tone@1"])
        self.assertEqual(loop_rules.decide(config(), state)["action"], "replay")

    def test_an_incomplete_control_run_with_each_result_an_n_a_does_not_end_the_loop(self):
        state = self.control_run("incomplete", session_1=["policy@1", "tone@1"], session_2=["tone@1", "policy@1"])
        self.assertEqual(loop_rules.decide(config(), state)["action"], "retry")

    def test_an_evaluator_that_applies_to_no_session_is_removed_with_its_reason_when_a_change_is_needed(self):
        state = self.control_run("complete", session_1=["tone@1"], session_2=["tone@1", "policy@1"])
        self.assertEqual(loop_rules.unused_evaluators(state), [{
            "evaluator": "tone@1",
            "reason": "It applies to no session of the cohort. In the Runs of the Control Experiment, "
                      "it gave an N/A for each session.",
        }])
        self.assertTrue(loop_rules.leaves_settings("needs_change"))

    def test_an_unused_evaluator_is_reported_but_stays_in_the_settings_while_the_control_experiment_goes_on(self):
        state = self.control_run("complete", session_1=["tone@1"], session_2=["tone@1"])
        self.assertEqual(loop_rules.unused_evaluators(state), [{
            "evaluator": "tone@1",
            "reason": "It applies to no session of the cohort. In the Runs of the Control Experiment, "
                      "it gave an N/A for each session.",
        }])
        self.assertFalse(loop_rules.leaves_settings("replay"))

    def test_a_loop_that_ends_after_the_control_experiment_keeps_its_evaluators_and_reports_each_unused_one(self):
        state = self.control_run("complete", session_1=["tone@1", "policy@1"], session_2=["tone@1", "policy@1"])
        reason = loop_rules.EVALUATOR_APPLIES_TO_NO_SESSION
        self.assertEqual(loop_rules.unused_evaluators(state), [
            {"evaluator": "policy@1", "reason": reason}, {"evaluator": "tone@1", "reason": reason},
        ])
        for ending in ("stop_no_evaluator", "stop_success", "stop_budget", "stop_incomplete", "stop_idle"):
            self.assertFalse(loop_rules.leaves_settings(ending), ending)

    def test_an_incomplete_control_run_reports_no_unused_evaluator(self):
        state = self.control_run("incomplete", session_1=["tone@1"], session_2=["tone@1"])
        self.assertEqual(loop_rules.unused_evaluators(state), [])

    def test_no_evaluator_is_reported_after_a_run_of_a_later_experiment(self):
        state = self.control_run("complete", session_1=["tone@1"], session_2=["tone@1"])
        add_experiment(state, {"system_prompt": "Be brief."}, "fail")
        self.assertEqual(loop_rules.unused_evaluators(state), [])


class IncompleteLimitTest(unittest.TestCase):
    def test_two_incomplete_runs_in_a_row_stop_the_loop(self):
        cfg, state = config(), new_state()
        add_run(state, "incomplete")
        self.assertEqual(loop_rules.decide(cfg, state)["action"], "retry")
        add_run(state, "incomplete")
        step = loop_rules.decide(cfg, state)
        self.assertEqual((step["action"], step["reason"]), ("stop_incomplete", "Two Runs in a row could not be scored."))
        self.assertEqual(loop_rules.end_state(step["action"]), {"status": "failed", "outcome": "error"})

    def test_two_incomplete_runs_in_a_row_in_experiment_2_end_experiment_2_and_ask_for_a_change(self):
        cfg, state = config(target="0.9"), new_state()
        add_run(state, "fail")
        add_run(state, "fail")
        add_experiment(state, {"model": "model-b"}, "fail", "fail")
        add_experiment(state, {"model": "model-c"}, "pass", "incomplete")
        self.assertEqual(loop_rules.decide(cfg, state)["action"], "retry")
        add_run(state, "incomplete")
        step = loop_rules.decide(cfg, state)
        self.assertEqual((step["action"], step["experiment"]), ("needs_change", 3))

    def test_two_experiments_in_a_row_that_incomplete_runs_end_end_the_loop_with_an_error(self):
        cfg, state = config(target="0.9", budget_usd="5.00"), new_state()
        add_run(state, "fail")
        add_run(state, "fail")
        add_experiment(state, {"model": "model-b"}, "fail", "fail")
        add_experiment(state, {"model": "model-c"}, "incomplete", "incomplete")
        add_experiment(state, {"system_prompt": "Be brief."}, "incomplete", "pass", "incomplete")
        self.assertEqual(loop_rules.decide(cfg, state)["action"], "retry")
        add_run(state, "incomplete")
        step = loop_rules.decide(cfg, state)
        self.assertEqual((step["action"], step["reason"]), (
            "stop_incomplete", "Two Experiments in a row ended because two Runs in a row could not be scored."))
        self.assertEqual(loop_rules.end_state(step["action"]), {"status": "failed", "outcome": "error"})

    def test_an_experiment_that_incomplete_runs_end_counts_for_the_limit_on_experiments(self):
        cfg, state = config(target="0.9", max_experiments=1), new_state()
        add_run(state, "fail")
        add_run(state, "fail")
        add_experiment(state, {"model": "model-b"}, "incomplete", "incomplete")
        step = loop_rules.decide(cfg, state)
        self.assertEqual((step["action"], step["reason"]), ("stop_attempt_cap", "The limit on Experiments was reached."))
        self.assertEqual(loop_rules.end_state(step["action"]), {"status": "completed", "outcome": "max_experiments"})

    def test_a_complete_experiment_between_two_ended_experiments_resets_the_count(self):
        cfg, state = config(target="0.9"), new_state()
        add_run(state, "fail")
        add_run(state, "fail")
        add_experiment(state, {"model": "model-b"}, "incomplete", "incomplete")
        add_experiment(state, {"model": "model-c"}, "fail", "fail")
        add_experiment(state, {"system_prompt": "Be brief."}, "incomplete", "incomplete")
        step = loop_rules.decide(cfg, state)
        self.assertEqual((step["action"], step["experiment"]), ("needs_change", 4))

    def test_an_experiment_that_incomplete_runs_end_has_the_state_incomplete(self):
        cfg, state = config(target="0.9"), new_state()
        add_run(state, "fail")
        add_run(state, "fail")
        add_experiment(state, {"model": "model-b"}, "incomplete")
        self.assertEqual(loop_rules.experiment_state(cfg, state, 1), "running")
        add_run(state, "incomplete")
        self.assertEqual([loop_rules.experiment_state(cfg, state, n) for n in (0, 1)], ["complete", "incomplete"])

    def test_a_control_experiment_that_incomplete_runs_end_is_still_running_when_the_loop_ends(self):
        cfg, state = config(), new_state()
        add_run(state, "incomplete")
        add_run(state, "incomplete")
        self.assertEqual(loop_rules.experiment_state(cfg, state, 0), "running")

    def test_a_complete_run_between_two_incomplete_runs_resets_the_count(self):
        cfg, state = config(), new_state()
        for outcome in ("incomplete", "pass", "incomplete"):
            add_run(state, outcome)
        self.assertEqual(loop_rules.decide(cfg, state)["action"], "retry")

    def test_an_incomplete_run_of_the_previous_experiment_does_not_count(self):
        cfg, state = config(), new_state()
        add_run(state, "incomplete")
        add_run(state, "fail")
        add_experiment(state, {"model": "model-b"}, "incomplete")
        self.assertEqual(loop_rules.decide(cfg, state)["action"], "retry")

    def test_the_limit_comes_before_the_budget_and_the_run_cap(self):
        state = new_state()
        add_run(state, "incomplete")
        add_run(state, "incomplete")
        self.assertEqual(loop_rules.decide(config(budget_usd="0.10", max_experiments=2), state)["action"], "stop_incomplete")


class IdleLimitTest(unittest.TestCase):
    WAITING_SINCE = datetime(2026, 11, 16, 12, 0, tzinfo=timezone.utc)

    def decide(self, state, hours=None, cfg=None):
        now = None if hours is None else self.WAITING_SINCE + timedelta(hours=hours)
        return loop_rules.decide(cfg or config(target="0.9"), state, now, self.WAITING_SINCE if hours is not None else None)

    def setUp(self):
        self.state = new_state()
        add_run(self.state, "fail")
        add_run(self.state, "fail")

    def test_more_than_24_hours_in_needs_change_stops_the_loop(self):
        step = self.decide(self.state, hours=24.5)
        self.assertEqual(step["action"], "stop_idle")
        self.assertIn("24 hours", step["reason"])
        self.assertEqual(loop_rules.end_state(step["action"]), {"status": "cancelled", "outcome": "stopped_idle"})

    def test_a_loop_whose_change_arrived_is_not_idle(self):
        add_experiment(self.state, {"model": "model-b"})
        step = self.decide(self.state, hours=100)
        self.assertEqual((step["action"], step["experiment"]), ("replay", 1))

    def test_24_hours_or_less_still_needs_a_change(self):
        self.assertEqual(self.decide(self.state, hours=24)["action"], "needs_change")
        self.assertEqual(self.decide(self.state, hours=1)["action"], "needs_change")

    def test_the_idle_limit_is_not_checked_without_both_times(self):
        self.assertEqual(self.decide(self.state)["action"], "needs_change")
        later = self.WAITING_SINCE + timedelta(days=9)
        self.assertEqual(loop_rules.decide(config(target="0.9"), self.state, later)["action"], "needs_change")

    def test_a_loop_that_is_not_waiting_for_a_change_never_goes_idle(self):
        state = new_state()
        add_run(state, None)
        self.assertEqual(self.decide(state, hours=100)["action"], "collect")
        state = new_state()
        add_run(state, "pass")
        self.assertEqual(self.decide(state, hours=100)["action"], "replay")

    def test_a_pass_comes_before_the_idle_limit(self):
        state = new_state()
        add_run(state, "pass")
        add_run(state, "pass")
        self.assertEqual(self.decide(state, hours=100)["action"], "stop_success")


class ConfirmationTest(unittest.TestCase):
    """An Experiment that reaches the target gets n confirmation Runs, and passes only when they reach it too (sc-613).

    With n = 2 and k = 2, a set of two passing Runs has a mean of 1.0. A set in which Case 2 fails one Run has a
    mean of 0.5, because the pass^2 of Case 2 is then 0.
    """

    def experiment_1(self, *outcomes: str) -> dict:
        state = new_state()
        add_run(state, "fail")
        add_run(state, "fail")
        add_experiment(state, {"model": "model-b"}, *outcomes)
        return state

    def test_an_experiment_at_the_target_after_n_runs_gets_n_more_runs_and_does_not_pass_before_them(self):
        cfg = config(target="0.9")
        state = self.experiment_1("pass", "pass")
        self.assertEqual(loop_rules.experiment_state(cfg, state, 1), "confirming")
        self.assertEqual(loop_rules.decide(cfg, state)["action"], "replay")
        add_run(state, "pass")
        self.assertEqual(loop_rules.decide(cfg, state)["action"], "replay")
        add_run(state, "pass")
        step = loop_rules.decide(cfg, state)
        self.assertEqual((step["action"], step["experiment"]), ("stop_success", 1))
        self.assertEqual(loop_rules.experiment_state(cfg, state, 1), "passed")

    def test_an_experiment_that_misses_the_target_on_the_confirmation_runs_does_not_pass_and_a_change_is_next(self):
        # The mean of all four Runs is 0.75 and reaches the target, but the confirmation Runs alone have a mean
        # of 0.5. The Experiment must not pass, so the decision cannot mix the two sets of Runs.
        cfg = config(target="0.75")
        state = self.experiment_1("pass", "pass", "pass", "fail")
        self.assertEqual(loop_rules.experiment_scores(state, 1, 2)["mean"], Fraction(3, 4))
        step = loop_rules.decide(cfg, state)
        self.assertEqual((step["action"], step["experiment"]), ("needs_change", 2))
        self.assertEqual(loop_rules.experiment_state(cfg, state, 1), "not_passed")

    def test_an_experiment_below_the_target_gets_no_confirmation_runs(self):
        cfg = config(target="0.9")
        state = self.experiment_1("pass", "fail")
        self.assertEqual(loop_rules.experiment_state(cfg, state, 1), "complete")
        self.assertEqual(loop_rules.decide(cfg, state)["action"], "needs_change")

    def test_the_control_experiment_gets_no_confirmation_runs(self):
        cfg, state = config(target="0.9"), new_state()
        add_run(state, "pass")
        add_run(state, "pass")
        self.assertEqual(loop_rules.experiment_state(cfg, state, 0), "complete")
        self.assertEqual(loop_rules.decide(cfg, state)["action"], "stop_success")

    def test_a_session_that_goes_from_consistent_pass_to_consistent_fail_does_not_stop_a_pass(self):
        # Four sessions. In the Control Experiment only Case 1 passes. In Experiment 1 Case 1 fails each Run,
        # and the three others pass each Run, so each set of Runs has a mean of 0.75.
        cfg, state = config(target="0.75"), new_state()
        sessions = [f"recorded-{n}" for n in range(1, 5)]
        state["preflight"]["members"] = {session: f"Case {n}" for n, session in enumerate(sessions, start=1)}

        def run(passing: set[str]) -> None:
            add_run(state, "fail")["result"]["verdicts"] = {
                session: PASSING if session in passing else FAILING for session in sessions}

        for _ in range(2):
            run({"recorded-1"})
        state["experiments"].append({"number": 1, "override": {"model": "model-b"}, "change": "Change 1", "runs": []})
        for _ in range(4):
            run({"recorded-2", "recorded-3", "recorded-4"})
        self.assertEqual(loop_rules.experiment_scores(state, 0, 2)["sessions"]["recorded-1"]["group"], "consistent_pass")
        self.assertEqual(loop_rules.experiment_scores(state, 1, 2)["sessions"]["recorded-1"]["group"], "consistent_fail")
        step = loop_rules.decide(cfg, state)
        self.assertEqual((step["action"], step["experiment"]), ("stop_success", 1))

    def test_the_sets_of_runs_follow_the_order_of_the_complete_runs_and_skip_an_incomplete_run(self):
        cfg = config(target="0.9")
        state = self.experiment_1("pass", "incomplete", "pass")
        first, confirmation = loop_rules.run_sets(cfg, state, 1)
        self.assertEqual((len(first), len(confirmation)), (2, 0))
        self.assertEqual(loop_rules.experiment_state(cfg, state, 1), "confirming")
        add_run(state, "pass")
        add_run(state, "incomplete")
        self.assertEqual(loop_rules.decide(cfg, state)["action"], "retry")
        add_run(state, "pass")
        first, confirmation = loop_rules.run_sets(cfg, state, 1)
        self.assertEqual((len(first), len(confirmation)), (2, 2))
        self.assertEqual(loop_rules.decide(cfg, state)["action"], "stop_success")

    def test_the_budget_can_end_the_loop_during_the_confirmation_runs(self):
        state = self.experiment_1("pass", "pass", "pass")
        step = loop_rules.decide(config(target="0.9", budget_usd="0.50"), state)
        self.assertEqual(step["action"], "stop_budget")
        state["budget_stop"] = "The next replay was estimated at $0.10 and would exceed the budget."
        self.assertEqual(loop_rules.decide(config(target="0.9"), state)["action"], "stop_budget")
        self.assertEqual(loop_rules.experiment_state(config(target="0.9"), state, 1), "confirming")

    def test_two_incomplete_confirmation_runs_in_a_row_end_the_experiment_and_a_change_is_next(self):
        cfg = config(target="0.9")
        state = self.experiment_1("pass", "pass", "incomplete", "incomplete")
        self.assertEqual(loop_rules.experiment_state(cfg, state, 1), "incomplete")
        step = loop_rules.decide(cfg, state)
        self.assertEqual((step["action"], step["experiment"]), ("needs_change", 2))

    def test_the_limit_on_experiments_does_not_stop_the_confirmation_runs(self):
        state = self.experiment_1("pass", "pass")
        self.assertEqual(loop_rules.decide(config(target="0.9", max_experiments=1), state)["action"], "replay")

    def test_the_idle_limit_does_not_stop_the_confirmation_runs(self):
        state = self.experiment_1("pass", "pass")
        since = datetime(2026, 12, 1, tzinfo=timezone.utc)
        step = loop_rules.decide(config(target="0.9"), state, since + timedelta(days=3), since)
        self.assertEqual(step["action"], "replay")

    def test_the_report_keeps_the_mean_of_the_first_runs_and_the_mean_of_the_confirmation_runs_apart(self):
        state = self.experiment_1("pass", "pass", "pass", "fail")
        report = loop_rules.experiment_report(config(target="0.9"), state, 1)
        self.assertEqual((report["mean"], report["confirmation_mean"]), ("1.0000", "0.5000"))
        self.assertEqual({(s["passes"], s["runs"]) for s in report["sessions"]}, {(2, 2)})

    def test_an_experiment_with_no_confirmation_runs_has_no_confirmation_mean(self):
        report = loop_rules.experiment_report(config(target="0.9"), self.experiment_1("pass", "pass", "pass"), 1)
        self.assertEqual((report["mean"], report["confirmation_mean"]), ("1.0000", None))


class ControlMeanTest(unittest.TestCase):
    """The mean pass^k of the Control Experiment, and what a Loop does with it (sc-612)."""

    WAITING_SINCE = IdleLimitTest.WAITING_SINCE

    def control(self, *runs: dict[str, dict[str, bool | None]]) -> dict:
        """A Control Experiment with one complete Run for each map of session to verdicts."""
        state = new_state()
        for verdicts in runs:
            failed = any(value is False for refs in verdicts.values() for value in refs.values())
            add_run(state, "fail" if failed else "pass")["result"]["verdicts"] = verdicts
        return state

    def test_pass_k_is_the_tau_bench_estimate(self):
        self.assertEqual(loop_rules.pass_k(3, 5, 2), Fraction(3, 10))
        self.assertEqual(loop_rules.pass_k(1, 2, 2), 0)
        self.assertEqual(loop_rules.pass_k(4, 4, 3), 1)

    def test_a_session_with_4_passes_in_5_runs_and_k_3_has_a_pass_k_of_0_40(self):
        self.assertEqual(loop_rules.mean_text(loop_rules.pass_k(4, 5, 3)), "0.4000")

    def test_a_session_passes_a_run_when_each_evaluator_that_applies_gives_a_pass(self):
        both = {"policy@1": True, "tone@1": True}
        state = self.control(
            {"recorded-1": both, "recorded-2": {"policy@1": True, "tone@1": False}},
            {"recorded-1": both, "recorded-2": both},
        )
        scores = loop_rules.experiment_scores(state, 0, 2)
        self.assertEqual(scores["mean"], Fraction(1, 2))
        self.assertEqual(scores["sessions"], {"recorded-1": {"group": "consistent_pass"},
                                              "recorded-2": {"group": "inconsistent"}})

    def test_a_session_to_which_no_evaluator_applies_is_not_in_the_mean_and_has_no_group(self):
        n_a = {"policy@1": None, "tone@1": None}
        state = self.control({"recorded-1": {"policy@1": False, "tone@1": False}, "recorded-2": n_a},
                             {"recorded-1": {"policy@1": False, "tone@1": True}, "recorded-2": n_a})
        for run in state["experiments"][0]["runs"]:
            run["result"]["n_a"] = {"recorded-2": ["policy@1", "tone@1"]}
        scores = loop_rules.experiment_scores(state, 0, 2)
        self.assertEqual(scores["mean"], 0)
        self.assertEqual(scores["sessions"]["recorded-2"], {"group": None})
        self.assertEqual(scores["sessions"]["recorded-1"], {"group": "consistent_fail"})

    def test_the_sessions_follow_the_cohort_order_that_the_preflight_recorded(self):
        # PostgreSQL keeps the preflight as jsonb, which can give the keys of `members` back in another order.
        state = self.mixed()
        state["preflight"] = state["preflight"] | {"members": {"recorded-2": "Case 2", "recorded-1": "Case 1"},
                                                   "member_order": ["recorded-1", "recorded-2"]}
        self.assertEqual(list(loop_rules.experiment_scores(state, 0, 2)["sessions"]), ["recorded-1", "recorded-2"])

    def test_the_mean_is_shown_to_four_places(self):
        self.assertEqual(loop_rules.mean_text(Fraction(2, 3)), "0.6667")
        self.assertEqual(loop_rules.mean_text(Fraction(1)), "1.0000")

    def mixed(self) -> dict:
        both, failed = {"policy@1": True, "tone@1": True}, {"policy@1": False, "tone@1": True}
        return self.control({"recorded-1": both, "recorded-2": failed}, {"recorded-1": both, "recorded-2": both})

    def test_a_loop_below_the_default_target_waits_for_a_change_until_the_wait_limit(self):
        state = self.mixed()
        self.assertEqual(loop_rules.decide(config(), state)["action"], "needs_change")
        late = loop_rules.decide(config(), state, self.WAITING_SINCE + timedelta(hours=24.5), self.WAITING_SINCE)
        self.assertEqual((late["action"], late["reason"]), ("stop_idle", "The Loop waited more than 24 hours for a change."))
        self.assertEqual(loop_rules.end_state(late["action"]), {"status": "cancelled", "outcome": "stopped_idle"})

    def test_a_target_ends_the_wait_and_the_loop_asks_for_the_first_change(self):
        step = loop_rules.decide(config(target="0.9"), self.mixed())
        self.assertEqual((step["action"], step["experiment"]), ("needs_change", 1))

    def test_a_target_from_the_start_that_the_control_experiment_reaches_is_already_passing(self):
        for target in ("0.5", "0.25"):
            with self.subTest(target=target):
                step = loop_rules.decide(config(target=target), self.mixed())
                self.assertEqual((step["action"], step["experiment"]), ("stop_success", 0))

    def test_a_pass_of_the_control_experiment_comes_before_the_budget(self):
        step = loop_rules.decide(config(target="0.5", budget_usd="0.10"), self.mixed())
        self.assertEqual(step["action"], "stop_success")
        self.assertEqual(loop_rules.decide(config(budget_usd="0.10"), self.mixed())["action"], "stop_budget")

    def test_the_control_experiment_is_not_complete_before_its_n_runs(self):
        state = self.control({"recorded-1": {"policy@1": True, "tone@1": True},
                              "recorded-2": {"policy@1": True, "tone@1": True}})
        self.assertEqual(loop_rules.experiment_state(config(), state, 0), "running")
        self.assertEqual(loop_rules.decide(config(), state)["action"], "replay")

    def test_the_evaluators_that_apply_to_no_session_leave_when_the_loop_waits_for_a_change(self):
        state = self.mixed()
        for run in state["experiments"][0]["runs"]:
            run["result"]["n_a"] = {"recorded-1": ["tone@1"], "recorded-2": ["tone@1"]}
        self.assertTrue(loop_rules.leaves_settings("needs_change"))
        self.assertEqual(loop_rules.unused_evaluators(state), [{
            "evaluator": "tone@1",
            "reason": "It applies to no session of the cohort. In the Runs of the Control Experiment, it gave an N/A for each session.",
        }])


class ExperimentReportTest(unittest.TestCase):
    """What the API shows for one Experiment: its mean, and the numbers of each session (sc-611)."""

    MEMBERS = {f"recorded-{n}": f"Case {n}" for n in range(1, 5)}

    def state(self, *runs: dict[str, dict]) -> dict:
        """A Control Experiment of four sessions, one complete Run for each map of session to verdicts.
        `tone@1` gave an N/A for Case 4 in each Run, and `policy@1` applies to no session."""
        state = new_state()
        state["preflight"] = state["preflight"] | {"members": self.MEMBERS, "member_order": list(self.MEMBERS)}
        for verdicts in runs:
            run = add_run(state, "pass")
            run["result"] |= {"verdicts": verdicts,
                              "n_a": {"recorded-4": ["policy@1", "tone@1"]} | {
                                  f"recorded-{n}": ["policy@1"] for n in range(1, 4)}}
        return state

    @staticmethod
    def scores(report: dict) -> list[dict]:
        """The numbers of each session that come from its passes. A test of the cost is elsewhere."""
        keys = ("session_id", "counts", "passes", "runs", "pass_k", "group")
        return [{key: session[key] for key in keys} for session in report["sessions"]]

    @staticmethod
    def verdicts(*passed: bool) -> dict:
        verdicts = {f"recorded-{n}": {"policy@1": None, "tone@1": ok} for n, ok in enumerate(passed, start=1)}
        return verdicts | {"recorded-4": {"policy@1": None, "tone@1": None}}

    def test_each_session_that_counts_has_one_of_the_three_groups_and_the_mean_leaves_out_the_others(self):
        state = self.state(*[self.verdicts(True, n != 2, False) for n in range(1, 6)])
        report = loop_rules.experiment_report(config(n=5, k=3), state, 0)
        self.assertEqual(report["mean"], "0.4666666666666666666666666667")
        self.assertEqual(self.scores(report), [
            {"session_id": "recorded-1", "counts": True, "passes": 5, "runs": 5, "pass_k": "1.0000", "group": "consistent_pass"},
            {"session_id": "recorded-2", "counts": True, "passes": 4, "runs": 5, "pass_k": "0.4000", "group": "inconsistent"},
            {"session_id": "recorded-3", "counts": True, "passes": 0, "runs": 5, "pass_k": "0.0000", "group": "consistent_fail"},
            {"session_id": "recorded-4", "counts": False, "passes": None, "runs": 5, "pass_k": None, "group": None},
        ])

    def test_before_its_n_runs_an_experiment_shows_the_passes_so_far_and_no_mean(self):
        state = self.state(self.verdicts(True, False, False))
        report = loop_rules.experiment_report(config(n=5, k=3), state, 0)
        self.assertIsNone(report["mean"])
        self.assertEqual(self.scores(report)[0],
                         {"session_id": "recorded-1", "counts": True, "passes": 1, "runs": 1, "pass_k": None, "group": None})

    def test_an_incomplete_run_is_not_one_of_the_runs(self):
        state = self.state(self.verdicts(True, True, True))
        add_run(state, "incomplete")
        self.assertEqual(loop_rules.experiment_report(config(), state, 0)["sessions"][0]["runs"], 1)


class BestExperimentTest(unittest.TestCase):
    """The best Experiment (sc-617, ADR 0010 point 27). In each Run of the Control Experiment Case 2 fails, so
    its mean pass^2 is 0.5."""

    def setUp(self):
        self.cfg, self.state = config(target="0.9"), new_state()
        add_run(self.state, "fail")
        add_run(self.state, "fail")

    def best(self):
        return loop_rules.best_experiment(self.cfg, self.state)

    def test_the_experiment_with_the_highest_mean_above_the_control_experiment_is_the_best(self):
        add_experiment(self.state, {"model": "model-b"}, "pass", "fail")
        add_experiment(self.state, {"model": "model-c"}, "pass", "pass")
        add_experiment(self.state, {"model": "model-d"}, "fail", "fail")
        self.assertEqual(self.best(), {"experiment": 2, "experiment_id": "exp-2", "override": {"model": "model-c"},
                                       "change": "Change 2", "mean": "1.0000", "runs": 2,
                                       "control_mean": "0.5000", "control_runs": 2})

    def test_no_experiment_is_the_best_when_none_has_a_mean_higher_than_the_control_experiment(self):
        # Case 2 passes 1 of 2 Runs: its pass^2 is 0, so the mean is 0.5, as in the Control Experiment.
        add_experiment(self.state, {"model": "model-b"}, "pass", "fail")
        self.assertIsNone(self.best())

    def test_an_experiment_with_fewer_than_n_runs_is_not_the_best(self):
        add_experiment(self.state, {"model": "model-b"}, "pass", "incomplete", "incomplete")
        self.assertIsNone(self.best())

    def test_on_a_tie_the_earlier_experiment_is_the_best(self):
        add_experiment(self.state, {"model": "model-b"}, "pass", "pass")
        add_experiment(self.state, {"model": "model-c"}, "pass", "pass")
        self.assertEqual(self.best()["experiment"], 1)

    def test_the_mean_of_an_experiment_with_confirmation_is_over_all_of_its_runs(self):
        # Case 2 passes 3 of 4 Runs: C(3, 2) / C(4, 2) = 0.5. Case 1 passes each Run.
        add_experiment(self.state, {"model": "model-b"}, "pass", "pass", "pass", "fail")
        self.assertEqual({key: self.best()[key] for key in ("experiment", "mean", "runs")},
                         {"experiment": 1, "mean": "0.7500", "runs": 4})

    def test_the_control_experiment_is_never_the_best(self):
        self.assertIsNone(self.best())

    def named(self, outcome: str | None) -> dict:
        return loop_rules.named_best_experiment(self.cfg, self.state, outcome)

    def test_only_a_running_loop_and_a_loop_that_a_limit_ended_name_the_best_experiment(self):
        add_experiment(self.state, {"model": "model-b"}, "pass", "pass")
        for outcome in (None, "budget_reached", "max_experiments"):
            with self.subTest(outcome):
                self.assertEqual(self.named(outcome)["best_experiment"]["experiment"], 1)
        for outcome in ("passed", "already_passing", "error", "stopped_by_user", "stopped_idle"):
            with self.subTest(outcome):
                self.assertEqual(self.named(outcome), {"best_experiment": None, "no_experiment_did_better": False})

    def test_a_loop_says_that_no_experiment_did_better_when_an_experiment_with_its_n_runs_did_not(self):
        add_experiment(self.state, {"model": "model-b"}, "fail", "fail")
        self.assertEqual(self.named("max_experiments"), {"best_experiment": None, "no_experiment_did_better": True})

    def test_a_loop_with_no_experiment_that_has_its_n_runs_does_not_say_that_no_experiment_did_better(self):
        add_experiment(self.state, {"model": "model-b"}, "pass")
        self.assertEqual(self.named("budget_reached"), {"best_experiment": None, "no_experiment_did_better": False})


class ComparedWithTheControlExperimentTest(unittest.TestCase):
    """What each Experiment shows next to the Control Experiment (sc-617, ADR 0010 points 26 and 29). In each Run
    of the Control Experiment Case 2 fails."""

    def setUp(self):
        self.cfg, self.state = config(target="0.9"), new_state()
        for _ in range(2):
            add_run(self.state, "fail")["result"]["costs"] = {"recorded-1": "0.04", "recorded-2": "0.06"}

    def report(self, number: int) -> dict:
        return loop_rules.experiment_report(self.cfg, self.state, number)

    def test_a_session_with_fewer_passes_than_in_the_control_experiment_did_worse(self):
        # Case 1 passes 1 of 2 Runs (2 of 2 in the Control Experiment). Case 2 passes 1 of 2 (0 of 2).
        add_experiment(self.state, {"model": "model-b"}, "pass")
        add_run(self.state, "pass")["result"]["verdicts"] = {"recorded-1": FAILING, "recorded-2": FAILING}
        self.assertEqual(self.report(1)["worse_sessions"], ["recorded-1"])

    def test_no_session_did_worse_before_the_experiment_has_its_n_runs(self):
        add_experiment(self.state, {"model": "model-b"}, "fail")
        self.state["experiments"][1]["runs"][0]["result"]["verdicts"]["recorded-1"] = FAILING
        self.assertIsNone(self.report(1)["worse_sessions"])

    def test_no_session_of_the_control_experiment_did_worse(self):
        self.assertEqual(self.report(0)["worse_sessions"], [])

    def test_the_cost_of_a_session_adds_up_each_run_with_a_cost_next_to_the_control_experiment(self):
        add_experiment(self.state, {"model": "model-b"}, "pass", "incomplete", "pass")
        for run, costs in zip(self.state["experiments"][1]["runs"], (
                {"recorded-1": "0.10", "recorded-2": "0.20"}, {"recorded-1": "0.05"},
                {"recorded-1": "0.10", "recorded-2": None})):
            run["result"]["costs"] = costs
        first, second = self.report(1)["sessions"]
        self.assertEqual({key: first[key] for key in ("cost_usd", "cost_runs", "control_cost_usd", "control_cost_runs")},
                         {"cost_usd": "0.25", "cost_runs": 3, "control_cost_usd": "0.08", "control_cost_runs": 2})
        self.assertEqual({key: second[key] for key in ("cost_usd", "cost_runs", "control_cost_usd", "control_cost_runs")},
                         {"cost_usd": "0.20", "cost_runs": 1, "control_cost_usd": "0.12", "control_cost_runs": 2})


class RunSessionsTest(unittest.TestCase):
    """The result of each session in one Run (sc-617). In the Control Experiment `tone@1` gave an N/A for Case 2,
    so only `policy@1` counts for Case 2."""

    def setUp(self):
        self.state = new_state()
        control = add_run(self.state, "pass")["result"]
        control |= {"n_a": {"recorded-2": ["tone@1"]}, "costs": {"recorded-1": "0.04", "recorded-2": "0.06"},
                    "verdicts": {"recorded-1": PASSING, "recorded-2": {"policy@1": True, "tone@1": None}}}

    def sessions(self, number: int, result: dict) -> list[dict]:
        return loop_rules.run_sessions(self.state, number, result)

    def test_each_evaluation_says_whether_it_counts_and_an_n_a_in_the_control_experiment_does_not(self):
        self.assertEqual(self.sessions(0, self.state["experiments"][0]["runs"][0]["result"]), [
            {"session_id": "recorded-1", "result": "pass", "cost_usd": "0.04", "evaluations": {
                "policy@1": {"passed": True, "n_a": False, "counts": True},
                "tone@1": {"passed": True, "n_a": False, "counts": True}}},
            {"session_id": "recorded-2", "result": "pass", "cost_usd": "0.06", "evaluations": {
                "policy@1": {"passed": True, "n_a": False, "counts": True},
                "tone@1": {"passed": None, "n_a": True, "counts": False}}},
        ])

    def test_a_failed_evaluation_that_counts_fails_the_session_and_one_that_does_not_count_does_not(self):
        result = add_experiment(self.state, {"model": "model-b"}, "pass")["runs"][0]["result"]
        result["verdicts"] = {"recorded-1": FAILING, "recorded-2": {"policy@1": True, "tone@1": False}}
        self.assertEqual([session["result"] for session in self.sessions(1, result)], ["fail", "pass"])

    def test_after_the_control_experiment_an_n_a_where_the_evaluator_applies_is_a_fail(self):
        result = add_experiment(self.state, {"model": "model-b"}, "pass")["runs"][0]["result"]
        result |= {"n_a": {"recorded-1": ["tone@1"]},
                   "verdicts": {"recorded-1": {"policy@1": True, "tone@1": None}, "recorded-2": PASSING}}
        first = self.sessions(1, result)[0]
        self.assertEqual((first["result"], first["evaluations"]["tone@1"]),
                         ("fail", {"passed": None, "n_a": True, "counts": True}))

    def test_a_session_to_which_no_evaluator_applies_is_not_counted(self):
        self.state["experiments"][0]["runs"][0]["result"]["n_a"]["recorded-2"] = ["policy@1", "tone@1"]
        result = add_experiment(self.state, {"model": "model-b"}, "pass")["runs"][0]["result"]
        self.assertEqual([session["result"] for session in self.sessions(1, result)], ["pass", "not_counted"])

    def test_a_session_that_the_run_could_not_score_is_unscored(self):
        result = add_experiment(self.state, {"model": "model-b"}, "incomplete")["runs"][0]["result"]
        result |= {"verdicts": {"recorded-1": PASSING, "recorded-2": {"policy@1": None, "tone@1": None}},
                   "unscored_session_ids": ["recorded-2"]}
        self.assertEqual([session["result"] for session in self.sessions(1, result)], ["pass", "unscored"])

    def test_a_run_with_no_scores_has_each_session_unscored_with_no_evaluation(self):
        result = add_experiment(self.state, {"model": "model-b"}, "incomplete")["runs"][0]["result"]
        self.assertEqual(self.sessions(1, result)[0],
                         {"session_id": "recorded-1", "result": "unscored", "cost_usd": None, "evaluations": {}})


class DecidedRunTest(unittest.TestCase):
    """A collected Run as the Control Experiment decides it (sc-617): one decision for each session gives the
    counts, the result of each session and each row of the evidence."""

    def setUp(self):
        self.state = new_state()
        self.run = add_run(self.state, "incomplete")
        self.run["result"] |= {"verdicts": {"recorded-1": FAILING, "recorded-2": PASSING},
                               "unscored_session_ids": ["recorded-1"], "passed": 1, "failed": 1, "unscored": 2}
        self.run["evidence"] = [
            {"baseline_session_id": "recorded-1", "passed": False, "counts": True,
             "evaluations": {ref: {"passed": False} for ref in FAILING}},
            {"baseline_session_id": "recorded-1", "passed": None, "counts": True,
             "evaluations": {ref: {"passed": None} for ref in FAILING}},
            {"baseline_session_id": "recorded-2", "passed": True, "counts": True,
             "evaluations": {ref: {"passed": True} for ref in PASSING}},
        ]

    def test_a_session_that_the_run_could_not_score_counts_once_and_has_no_failed_row(self):
        decided = loop_rules.decided_run(self.state, 0, self.run)
        result = decided["result"]
        self.assertEqual((result["passed"], result["failed"], result["unscored"]), (1, 0, 1))
        self.assertEqual([row["passed"] for row in decided["evidence"]], [None, None, True])


class EndStateTest(LoopFixture):
    def test_each_stop_has_a_status_and_an_outcome(self):
        expected = {
            "stop_attempt_cap": ("completed", "max_experiments"),
            "stop_budget": ("completed", "budget_reached"),
            "stop_idle": ("cancelled", "stopped_idle"),
            "stop_incomplete": ("failed", "error"),
            "cancelled": ("cancelled", "stopped_by_user"),
            "error": ("failed", "error"),
        }
        for stop, (status, outcome) in expected.items():
            with self.subTest(stop):
                self.assertEqual(loop_rules.end_state(stop), {"status": status, "outcome": outcome})

    def test_a_pass_of_the_control_experiment_is_already_passing(self):
        self.assertEqual(loop_rules.end_state("stop_success", 0), {"status": "completed", "outcome": "already_passing"})

    def test_a_pass_of_any_other_experiment_is_passed(self):
        for experiment in (1, 2, 7):
            with self.subTest(experiment):
                self.assertEqual(loop_rules.end_state("stop_success", experiment), {"status": "completed", "outcome": "passed"})

    def test_a_pass_needs_the_experiment_that_passed(self):
        with self.assertRaises(ValueError):
            loop_rules.end_state("stop_success")

    def test_the_end_state_of_a_loop_that_decide_stopped(self):
        control = new_state()
        add_run(control, "pass")
        add_run(control, "pass")
        step = loop_rules.decide(config(), control)
        self.assertEqual(loop_rules.end_state(step["action"], step["experiment"])["outcome"], "already_passing")

        candidate = new_state()
        add_run(candidate, "fail")
        add_experiment(candidate, {"model": "model-b"}, "pass", "pass", "pass", "pass")
        step = loop_rules.decide(config(target="0.9"), candidate)
        self.assertEqual((step["action"], step["experiment"]), ("stop_success", 1))
        self.assertEqual(loop_rules.end_state(step["action"], step["experiment"])["outcome"], "passed")

    def test_every_stop_that_decide_returns_has_an_end_state(self):
        reached = {}
        state = new_state()
        add_run(state, "pass")
        add_run(state, "pass")
        reached["stop_success"] = loop_rules.decide(config(), state)

        state = new_state()
        add_run(state, "fail")
        add_run(state, "fail")
        reached["stop_idle"] = loop_rules.decide(
            config(target="0.9"), state, IdleLimitTest.WAITING_SINCE + timedelta(hours=25), IdleLimitTest.WAITING_SINCE)

        reached["stop_budget"] = loop_rules.decide(config(budget_usd="0.10"), state)
        add_experiment(state, {"model": "model-b"}, "fail", "fail")
        reached["stop_attempt_cap"] = loop_rules.decide(config(max_experiments=1, target="0.9"), state)

        state = new_state()
        add_run(state, "incomplete")
        add_run(state, "incomplete")
        reached["stop_incomplete"] = loop_rules.decide(config(), state)

        for expected, step in reached.items():
            with self.subTest(expected):
                self.assertEqual(step["action"], expected)
                loop_rules.end_state(step["action"], step.get("experiment"))

    def test_an_action_that_is_not_a_stop_has_no_end_state(self):
        for action in ("start_control", "replay", "retry", "needs_change", "collect", "resume_start", "running"):
            with self.subTest(action):
                with self.assertRaises(ValueError):
                    loop_rules.end_state(action)


class PureModuleTest(unittest.TestCase):
    # Parsing and arithmetic only: nothing here reaches the network, a database or the file system.
    ALLOWED_IMPORTS = {"__future__", "copy", "dataclasses", "datetime", "decimal", "fractions", "json", "math", "re",
                       "urllib.parse", "uuid"}
    TREE = ast.parse(Path(loop_rules.__file__).read_text(encoding="utf-8"))

    def test_the_module_reads_no_clock(self):
        # `datetime` is imported for the types and for the idle limit. The caller gives the current time.
        clock = {"now", "utcnow", "today", "fromtimestamp"}
        calls = {node.attr for node in ast.walk(self.TREE) if isinstance(node, ast.Attribute)}
        self.assertEqual(calls & clock, set())

    def test_the_module_imports_nothing_that_does_io(self):
        tree = self.TREE
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {alias.name for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                imported.add(("." * node.level) + (node.module or ""))
        self.assertEqual(imported - self.ALLOWED_IMPORTS, set())


if __name__ == "__main__":
    unittest.main()


class TargetComparisonTest(unittest.TestCase):
    def test_relative_target_closes_half_the_control_shortfall(self):
        cfg = {"n": 100, "k": 1, "improvement_over_control": "0.5"}
        for passes, expected in ((62, "0.81"), (95, "0.98"), (10, "0.55")):
            with self.subTest(passes=passes):
                state = new_state()
                add_run(state, "incomplete")
                for index in range(100):
                    add_run(state, "pass" if index < passes else "fail")["result"]["verdicts"] = {
                        session: PASSING if index < passes else FAILING for session in MEMBERS
                    }
                add_run(state, "pass")
                self.assertEqual(loop_rules.effective_target(cfg, state), Decimal(expected))

    def test_unscored_control_cannot_produce_a_pass(self):
        cfg = {"n": 2, "k": 1, "improvement_over_control": "0.5", "budget_usd": "10", "max_experiments": 3}
        state = new_state()
        add_run(state, "pass")
        self.assertIsNone(loop_rules.effective_target(cfg, state))
        self.assertFalse(loop_rules.reaches(Fraction(1), None))
        self.assertEqual(loop_rules.decide(cfg, state)["action"], "replay")
        add_experiment(state, {}, "pass", "pass", "pass", "pass")
        self.assertEqual(loop_rules.experiment_state(cfg, state, 1), "complete")

    def test_perfect_control_meets_the_relative_target(self):
        cfg = {"n": 1, "k": 1, "improvement_over_control": "0.5", "budget_usd": "10", "max_experiments": 3}
        state = new_state()
        add_run(state, "pass")
        decision = loop_rules.decide(cfg, state)
        self.assertEqual(decision["action"], "stop_success")
        self.assertEqual(loop_rules.effective_target(cfg, state), Decimal("1.00"))

    def test_absolute_target_keeps_its_precision_and_needs_no_control_score(self):
        self.assertEqual(loop_rules.effective_target({"target": "0.804000000000000001"}, new_state()),
                         Decimal("0.804000000000000001"))

    def test_candidate_and_confirmation_use_the_same_relative_target(self):
        cfg = {"n": 1, "k": 1, "improvement_over_control": "0.5"}
        for outcome, expected in (("fail", "not_passed"), ("pass", "passed")):
            with self.subTest(confirmation=outcome):
                state = new_state()
                add_run(state, "fail")
                add_experiment(state, {}, "pass")
                self.assertEqual(loop_rules.effective_target(cfg, state), Decimal("0.75"))
                self.assertEqual(loop_rules.experiment_state(cfg, state, 1), "confirming")
                add_run(state, outcome)
                self.assertEqual(loop_rules.experiment_state(cfg, state, 1), expected)

    def test_relative_target_rounded_to_100_percent_requires_perfect_candidate_and_confirmation(self):
        cfg = {"n": 1, "k": 1, "improvement_over_control": "0.75"}
        sessions = [f"recorded-{index}" for index in range(200)]

        def score(run: dict, passes: int) -> None:
            run["result"]["verdicts"] = {
                session: PASSING if index < passes else FAILING for index, session in enumerate(sessions)
            }

        for candidate, confirmation, expected in (
            (199, None, "complete"),
            (200, 199, "not_passed"),
            (200, 200, "passed"),
        ):
            with self.subTest(candidate=candidate, confirmation=confirmation):
                state = new_state()
                state["preflight"]["members"] = {session: session for session in sessions}
                score(add_run(state, "pass"), 198)
                self.assertEqual(loop_rules.effective_target(cfg, state), Decimal("1.00"))
                experiment = add_experiment(state, {}, "pass")
                score(experiment["runs"][0], candidate)
                if confirmation is not None:
                    self.assertEqual(loop_rules.experiment_state(cfg, state, 1), "confirming")
                    score(add_run(state, "pass"), confirmation)
                self.assertEqual(loop_rules.experiment_state(cfg, state, 1), expected)

    def test_comparison_rounding_keeps_exact_halfway_values_and_both_sides_of_the_boundary(self):
        for mean, target, expected in (
            ("0.79996", "0.80", True),
            ("0.796", "0.804", True),
            ("0.794", "0.804", False),
            ("0.805", "0.81", True),
            ("0.80499999999999999999999999999", "0.81", False),
            ("0.80", "0.805", False),
            ("0.80", "0.80499999999999999999999999999", True),
            ("0.995", "1.0", True),
            ("0.99499999999999999999999999999", "1.0", False),
            ("0", "0", True),
        ):
            with self.subTest(mean=mean, target=target):
                self.assertEqual(loop_rules.reaches(Fraction(mean), target), expected)
        self.assertFalse(loop_rules.reaches(None, "0"))

    def test_actual_score_reporting_does_not_replace_the_score_with_a_comparison_value(self):
        self.assertEqual(loop_rules.actual_mean_text(Fraction("0.79996")), "0.79996")
        self.assertEqual(loop_rules.actual_mean_text(Fraction("0.99996")), "0.99996")
        self.assertEqual(loop_rules.actual_mean_text(Fraction("0.996")), "0.9960")
        self.assertEqual(loop_rules.actual_mean_text(Fraction(2, 3)), "0.6666666666666666666666666667")

    def test_config_defaults_to_a_relative_target_and_preserves_an_explicit_zero(self):
        for settings in ({}, {"target": None}, {"target": "0"}, {"target": "0.804000000000000001"}):
            with self.subTest(settings=settings):
                cfg = loop_rules.validate_config(form(**settings))
                if settings.get("target") is None:
                    self.assertNotIn("target", cfg)
                    self.assertEqual(cfg["improvement_over_control"], "0.75")
                else:
                    self.assertEqual(cfg["target"], settings["target"])
                    self.assertNotIn("improvement_over_control", cfg)
