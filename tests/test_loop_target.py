"""SC-646 target comparisons through v1 routes, real steps and fake Kitaru."""

from decimal import Decimal

from evalve_backend.loops_api import _request_hash, _setup
from evalve_backend.loop_models import StartLoop
from test_steps import LOOPS, START, StepsTest


class LoopTargetTest(StepsTest):
    def start_cohort(self, size, **settings):
        for number in range(3, size + 1):
            self.kitaru.add_member(f"recorded-{number}")
        return self.started(**{"n": 1, "k": 1, "budget_usd": "1000"} | settings)

    def collect_score(self, loop_id, passes):
        self.kitaru.finish(self.latest_run(), cost="0", results={
            (index, "policy"): [index < passes] for index in range(len(self.kitaru.members))
        })
        return self.status(loop_id)

    def test_omitted_null_and_explicit_default_shares_reuse_the_same_start_without_preflight(self):
        reply = self.start()
        self.assertEqual(reply.status_code, 201, reply.text)
        loop_id = reply.json()["loop_id"]
        for settings in ({"target": None}, {"improvement_over_control": "0.750"}):
            with self.subTest(settings=settings):
                before = len(self.kitaru.requests)
                retry = self.start(settings)
                self.assertEqual(retry.status_code, 200, retry.text)
                self.assertEqual(retry.json()["loop_id"], loop_id)
                self.assertIsNone(retry.json()["setup"]["effective_target"])
                self.assertEqual(len(self.kitaru.requests) - before, 1)
        self.assertEqual(self.start({"target": "1.0"}).status_code, 409)
        self.assertEqual(len(self.kitaru.runs), 1)

    def test_an_omitted_target_retries_the_legacy_default_without_preflight(self):
        legacy = {"improvement_over_control": "0.5"}
        loop_id = self.started(**legacy)
        key = next(iter(self.store._starts))
        legacy_hash = _request_hash(_setup(StartLoop.model_validate(START | legacy)))
        self.store._starts[key] = loop_id, legacy_hash

        before = len(self.kitaru.requests)
        retry = self.start()
        self.assertEqual(retry.status_code, 200, retry.text)
        self.assertEqual(retry.json()["loop_id"], loop_id)
        self.assertEqual(retry.json()["setup"]["improvement_over_control"], "0.5")
        self.assertEqual(len(self.kitaru.requests) - before, 1)
        self.assertEqual(self.start(legacy).status_code, 200)
        self.assertEqual(self.start({"improvement_over_control": "0.75"}).status_code, 409)
        self.assertEqual(self.start({"name": "Changed settings"}).status_code, 409)
        self.assertEqual(len(self.kitaru.runs), 1)

    def test_an_omitted_target_conflicts_with_a_new_explicit_half_share(self):
        legacy = {"improvement_over_control": "0.5"}
        self.started(**legacy)
        self.assertEqual(self.start(legacy).status_code, 200)
        self.assertEqual(self.start().status_code, 409)

    def test_a_relative_target_is_exposed_after_control_scores(self):
        loop_id = self.start_cohort(5, target=None)
        self.assertNotIn("target", self.stored(loop_id)["config"])
        setup = self.status(loop_id)["setup"]
        self.assertIsNone(setup["target"])
        self.assertIsNone(setup["effective_target"])
        self.assertEqual(setup["improvement_over_control"], "0.75")
        self.assertEqual(setup["rigor"], "medium")
        detail = self.collect_score(loop_id, 3)
        self.assertEqual(detail["setup"]["effective_target"], "0.90")
        self.assertEqual(detail["next"]["action"], "needs_change")
        self.assertEqual(len(self.kitaru.runs), 1)

    def test_a_zero_target_is_met_by_a_control_score_of_zero(self):
        loop_id = self.start_cohort(2, target="0")
        detail = self.collect_score(loop_id, 0)
        self.assertEqual((detail["status"], detail["outcome"]), ("completed", "already_passing"))
        self.assertEqual(detail["experiments"][0]["mean"], "0.0000")
        self.assertIsNone(detail["winner"])
        self.assertEqual(len(self.kitaru.runs), 1)

    def test_a_stored_absolute_target_without_rigor_still_controls_the_loop(self):
        loop_id = self.start_cohort(2, target="1.0")
        del self.store._loops[loop_id]["config"]["rigor"]
        setup = self.status(loop_id)["setup"]
        self.assertIsNone(setup["rigor"])
        self.assertIsNone(setup["improvement_over_control"])
        self.assertEqual(Decimal(setup["effective_target"]), Decimal(1))
        self.assertEqual(self.collect_score(loop_id, 2)["outcome"], "already_passing")

    def test_control_at_99_point_6_percent_meets_the_default_and_reports_its_actual_score(self):
        loop_id = self.start_cohort(250)
        detail = self.collect_score(loop_id, 249)
        self.assertEqual((detail["status"], detail["outcome"]), ("completed", "already_passing"))
        self.assertEqual(detail["experiments"][0]["mean"], "0.9960")
        self.assertEqual(Decimal(detail["setup"]["effective_target"]), Decimal(1))
        self.assertIsNone(detail["experiments"][0]["confirmation_mean"])
        self.assertIsNone(detail["winner"])
        self.assertEqual(len(self.kitaru.runs), 1)

    def test_both_score_and_custom_target_round_for_comparison_and_keep_their_original_values(self):
        loop_id = self.start_cohort(250, target="0.804")
        detail = self.collect_score(loop_id, 199)
        self.assertEqual(detail["outcome"], "already_passing")
        self.assertEqual((detail["experiments"][0]["mean"], detail["setup"]["target"]), ("0.7960", "0.804"))
        self.assertEqual(self.stored(loop_id)["config"]["target"], "0.804")
        self.assertEqual(len(self.kitaru.runs), 1)

    def test_a_score_exactly_halfway_rounds_up(self):
        loop_id = self.start_cohort(200, target="0.81")
        detail = self.collect_score(loop_id, 161)
        self.assertEqual((detail["outcome"], detail["experiments"][0]["mean"]), ("already_passing", "0.8050"))

    def test_a_target_exactly_halfway_rounds_up_and_control_can_still_miss_it(self):
        loop_id = self.start_cohort(5, target="0.805")
        detail = self.collect_score(loop_id, 4)
        self.assertEqual(detail["next"]["action"], "needs_change")
        self.assertEqual((detail["experiments"][0]["mean"], detail["setup"]["target"]), ("0.8000", "0.805"))
        self.assertEqual(len(self.kitaru.runs), 1)

    def test_default_target_qualification_requires_n_fresh_confirmation_runs_with_their_own_score(self):
        loop_id = self.start_cohort(250, n=2, k=2)
        for _ in range(2):
            detail = self.collect_score(loop_id, 200)
        self.assertEqual(detail["next"]["action"], "needs_change")
        reply = self.propose(loop_id)
        self.assertEqual(reply.status_code, 201, reply.text)
        for _ in range(2):
            detail = self.collect_score(loop_id, 249)
        self.assertEqual((detail["status"], detail["experiments"][1]["state"]), ("running", "confirming"))
        detail = self.collect_score(loop_id, 249)
        self.assertEqual((detail["status"], detail["experiments"][1]["confirmation_mean"]), ("running", None))
        detail = self.collect_score(loop_id, 249)
        self.assertEqual((detail["status"], detail["outcome"]), ("completed", "passed"))
        self.assertEqual((detail["winner"]["mean"], detail["winner"]["confirmation_mean"]), ("0.9960", "0.9960"))
        self.assertEqual(len(self.kitaru.runs), 6)

    def test_a_confirmation_that_misses_an_absolute_target_asks_for_the_next_change(self):
        loop_id = self.start_cohort(250, target="1.0")
        self.collect_score(loop_id, 200)
        self.assertEqual(self.propose(loop_id).status_code, 201)
        detail = self.collect_score(loop_id, 249)
        self.assertEqual(detail["experiments"][1]["state"], "confirming")
        detail = self.collect_score(loop_id, 248)
        self.assertEqual((detail["status"], detail["next"]["action"], detail["needs"]["experiment"]),
                         ("running", "needs_change", 2))
        self.assertEqual((detail["experiments"][1]["mean"], detail["experiments"][1]["confirmation_mean"]),
                         ("0.9960", "0.9920"))
        self.assertIsNone(detail["winner"])

    def test_custom_target_qualification_and_confirmation_both_use_the_rounded_comparison(self):
        loop_id = self.start_cohort(250, target="0.804")
        self.collect_score(loop_id, 100)
        self.assertEqual(self.propose(loop_id).status_code, 201)
        detail = self.collect_score(loop_id, 199)
        self.assertEqual(detail["experiments"][1]["state"], "confirming")
        detail = self.collect_score(loop_id, 199)
        self.assertEqual((detail["outcome"], detail["winner"]["mean"], detail["winner"]["confirmation_mean"]),
                         ("passed", "0.7960", "0.7960"))
        self.assertEqual(detail["setup"]["target"], "0.804")

    def test_custom_target_confirmation_that_still_misses_asks_for_the_next_change(self):
        loop_id = self.start_cohort(250, target="0.804")
        self.collect_score(loop_id, 100)
        self.assertEqual(self.propose(loop_id).status_code, 201)
        self.collect_score(loop_id, 199)
        detail = self.collect_score(loop_id, 198)
        self.assertEqual((detail["next"]["action"], detail["experiments"][1]["state"]),
                         ("needs_change", "not_passed"))
        self.assertEqual(detail["experiments"][1]["confirmation_mean"], "0.7920")

    def test_a_custom_target_retry_keeps_precision_and_rejects_a_different_original_target(self):
        first = self.start({"target": "0.804000000000000001"})
        self.assertEqual(first.status_code, 201, first.text)
        retry = self.start({"target": "0.8040000000000000010"})
        self.assertEqual(retry.status_code, 200, retry.text)
        self.assertEqual(retry.json()["setup"]["target"], "0.804000000000000001")
        changed = self.start({"target": "0.804000000000000002"})
        self.assertEqual(changed.status_code, 409, changed.text)

    def test_change_evidence_reports_the_same_actual_mean_as_its_base_experiment(self):
        loop_id = self.start_cohort(2, n=3, k=2)
        self.collect_score(loop_id, 2)
        self.collect_score(loop_id, 2)
        detail = self.collect_score(loop_id, 1)
        self.assertEqual(detail["next"]["action"], "needs_change")
        self.assertEqual(detail["needs"]["base_experiment"], 0)
        self.assertEqual(detail["needs"]["mean"], "0.6666666666666666666666666667")
        self.assertEqual(detail["needs"]["mean"], detail["experiments"][0]["mean"])

    def test_the_contract_has_no_later_target_route_or_wait_and_exposes_a_nullable_effective_target(self):
        schema = self.api.app.openapi()
        self.assertNotIn(f"{LOOPS}/{{loop_id}}/target", schema["paths"])
        models = schema["components"]["schemas"]
        self.assertNotIn("SetTarget", models)
        self.assertNotIn("NeedsTarget", models)
        self.assertNotIn("needs_target", models["LoopDetail"]["properties"])
        self.assertNotIn("needs_target", models["LoopNext"]["properties"]["action"]["enum"])
        self.assertIn({"type": "null"}, models["LoopSetup"]["properties"]["effective_target"]["anyOf"])
