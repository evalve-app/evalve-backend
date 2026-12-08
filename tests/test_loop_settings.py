"""SC-609 acceptance checks through the v1 routes and the real Loop steps."""

import unittest
from decimal import Decimal

from fake_kitaru import AGENT_VERSION_ID, COHORT_VERSION_ID, FakeKitaru
from helpers import client
from memory_store import MemoryStore
from test_steps import LOOPS, OWNER, START


class LoopSettingsTest(unittest.TestCase):
    def setUp(self):
        self.kitaru = FakeKitaru(OWNER["Authorization"])
        self.store = MemoryStore()
        self.api = self.enterContext(client(self.kitaru, store=self.store, executor="kitaru"))

    def start(self, body=None, key="start"):
        return self.api.post(LOOPS, headers=OWNER | {"Idempotency-Key": key}, json=START if body is None else body)

    def cohort_size(self, size):
        self.kitaru.members = [f"recorded-{i}" for i in range(1, size + 1)]
        self.kitaru.cohort_versions[COHORT_VERSION_ID]["session_count"] = size
        for session_id in self.kitaru.members:
            self.kitaru.sessions[session_id] = {
                "id": session_id, "agent_version_id": AGENT_VERSION_ID, "cost": "0.05", "status": "completed",
                "cohort_version_ids": [COHORT_VERSION_ID],
            }

    def test_omitted_n_is_chosen_from_cohort_size_and_recorded_in_the_loop(self):
        for size, expected in ((8, 5), (9, 5), (10, 4), (20, 4), (50, 4), (51, 3), (60, 3)):
            with self.subTest(size=size):
                self.cohort_size(size)
                body = {key: value for key, value in START.items() if key not in ("n", "k")}
                body.update(name=f"Cohort {size}", budget_usd="100")
                reply = self.start(body, key=f"start-{size}")
                self.assertEqual(reply.status_code, 201, reply.text)
                detail = reply.json()
                self.assertEqual((detail["setup"]["n"], detail["setup"]["k"]), (expected, 2))
                saved = self.store.get_loop(None, detail["loop_id"])
                self.assertEqual(saved["config"]["n"], expected)
                self.assertEqual(len(saved["experiments"][0]["runs"]), 1)
                self.assertIsNotNone(saved["experiments"][0]["runs"][0]["run_id"])
                self.assertNotIn("required_consecutive_greens", saved["config"])
                self.assertNotIn("max_runs", saved["config"])

    def test_an_explicit_n_overrides_the_cohort_default(self):
        reply = self.start(START | {"n": 7, "k": 3})
        self.assertEqual(reply.status_code, 201, reply.text)
        self.assertEqual(reply.json()["setup"]["n"], 7)

    def test_judge_settings_are_saved_and_returned(self):
        judge_models = {"policy@1": "custom-judge"}
        reply = self.start(START | {"judge_models": judge_models, "judge_estimate_usd": "0.0020"})
        self.assertEqual(reply.status_code, 201, reply.text)
        detail = reply.json()
        saved = self.store.get_loop(None, detail["loop_id"])
        for settings in (detail["setup"], saved["config"]):
            self.assertEqual(settings["judge_models"], judge_models)
            self.assertEqual(settings["judge_estimate_usd"], "0.002")

    def test_judge_model_for_unselected_evaluator_is_refused(self):
        reply = self.start(START | {"judge_models": {"other@1": "custom-judge"}})
        self.assertEqual(reply.status_code, 422, reply.text)
        self.assertIn("other@1", reply.json()["detail"])
        self.assertEqual(len(self.kitaru.requests), 1)

    def test_k_larger_than_an_explicit_n_is_refused_before_preflight(self):
        reply = self.start(START | {"n": 2, "k": 3})
        self.assertEqual(reply.status_code, 422, reply.text)
        self.assertEqual(reply.json()["detail"], "k (3) must not exceed n (2). Choose n at least as large as k, or reduce k.")
        self.assertEqual(len(self.kitaru.requests), 1)
        self.assertEqual(self.store.list_loops(None), [])

    def test_k_larger_than_the_default_n_is_refused_without_creating_a_loop(self):
        self.cohort_size(60)
        body = {key: value for key, value in START.items() if key != "n"}
        reply = self.start(body | {"k": 4})
        self.assertEqual(reply.status_code, 422, reply.text)
        self.assertEqual(reply.json()["detail"], "k (4) must not exceed n (3). Choose n at least as large as k, or reduce k.")
        self.assertEqual(self.store.list_loops(None), [])
        self.assertEqual(len(self.kitaru.requests_to("POST", r"/api/v1/experiments")), 0)
        self.assertEqual(len(self.kitaru.requests_to("POST", r"/api/v1/experiments/[^/]+/runs")), 0)

    def test_an_experiment_limit_is_required_with_no_backend_default(self):
        body = {key: value for key, value in START.items() if key != "max_experiments"}
        reply = self.start(body)
        self.assertEqual(reply.status_code, 422, reply.text)
        self.assertEqual(reply.json()["detail"], "Invalid or missing input at body.max_experiments.")
        self.assertEqual(len(self.kitaru.requests), 1)
        self.assertEqual(self.store.list_loops(None), [])

    def test_a_start_with_no_target_persists_and_returns_the_default(self):
        reply = self.start()
        self.assertEqual(reply.status_code, 201, reply.text)
        self.assertIsNone(reply.json()["setup"]["effective_target"])
        self.assertEqual(reply.json()["setup"]["rigor"], "medium")
        self.assertEqual(self.store.get_loop(None, reply.json()["loop_id"])["config"]["improvement_over_control"], "0.75")
        self.assertEqual(len(self.kitaru.requests_to("POST", r"/api/v1/experiments/[^/]+/runs")), 1)

    def test_target_accepts_both_boundaries_and_exact_decimal_strings(self):
        for index, target in enumerate((0, 1, "0.750000000000000001")):
            with self.subTest(target=target):
                reply = self.start(START | {"name": f"Target {index}", "target": target}, key=f"target-{index}")
                self.assertEqual(reply.status_code, 201, reply.text)
                self.assertEqual(Decimal(reply.json()["setup"]["target"]), Decimal(str(target)))

    def test_counts_and_target_refuse_invalid_values_without_preflight(self):
        for field, values in {
            "n": (0, -1, True, 2.5, "5"),
            "k": (0, -1, True, 2.5, "3"),
            "max_experiments": (0, -1, True, 2.5, "6", None),
            "target": (-0.01, 1.01, "NaN", "Infinity", True),
        }.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    before = len(self.kitaru.requests)
                    reply = self.start(START | {field: value})
                    self.assertEqual(reply.status_code, 422, reply.text)
                    self.assertEqual(len(self.kitaru.requests) - before, 1)
        self.assertEqual(self.store.list_loops(None), [])

    def test_removed_settings_are_refused(self):
        for field in ("required_consecutive_greens", "max_runs"):
            with self.subTest(field=field):
                reply = self.start(START | {field: 3})
                self.assertEqual(reply.status_code, 422, reply.text)
                self.assertEqual(reply.json()["detail"], f"Invalid or missing input at body.{field}.")

    def test_five_runs_and_six_experiments_project_sixty_five_complete_runs_and_their_cost(self):
        reply = self.start(START | {"n": 5, "k": 3, "max_experiments": 6})
        self.assertEqual(reply.status_code, 201, reply.text)
        self.assertEqual(reply.json()["worst_case"], {"runs": 65, "estimated_cost_usd": "6.50"})
        self.assertEqual(len(self.kitaru.requests_to("POST", r"/api/v1/experiments/[^/]+/runs")), 1)

    def test_the_projection_uses_the_initial_larger_estimate_and_is_not_clipped_to_the_budget(self):
        reply = self.start(START | {"n": 5, "max_experiments": 6, "control_estimate_usd": "0.25", "budget_usd": "0.25"})
        self.assertEqual(reply.status_code, 201, reply.text)
        self.assertEqual(reply.json()["worst_case"], {"runs": 65, "estimated_cost_usd": "16.25"})
        self.assertEqual(len(self.kitaru.runs), 1)

    def test_an_unaffordable_first_control_run_creates_no_loop_experiment_or_run(self):
        for _ in range(2):
            reply = self.start(START | {"budget_usd": "0.05"})
            self.assertEqual(reply.status_code, 422, reply.text)
            self.assertEqual(reply.json()["detail"], "The next replay was estimated at $0.10 and would exceed the budget.")
            self.assertEqual(self.store.list_loops(None), [])
        self.assertEqual(len(self.kitaru.requests_to("POST", r"/api/v1/experiments")), 0)
        self.assertEqual(len(self.kitaru.requests_to("POST", r"/api/v1/experiments/[^/]+/runs")), 0)

    def test_an_omitted_n_retry_reuses_the_stored_default_and_original_projection_without_preflight(self):
        self.cohort_size(20)
        body = {key: value for key, value in START.items() if key not in ("n", "k")}
        reply = self.start(body)
        self.assertEqual(reply.status_code, 201, reply.text)
        first = reply.json()
        self.cohort_size(60)
        before = len(self.kitaru.requests)
        retry = self.start(body)
        self.assertEqual(retry.status_code, 200, retry.text)
        self.assertEqual(retry.json()["loop_id"], first["loop_id"])
        self.assertEqual((retry.json()["setup"]["n"], retry.json()["setup"]["k"]), (4, 2))
        self.assertEqual(retry.json()["worst_case"], first["worst_case"])
        self.assertEqual(len(self.kitaru.requests) - before, 1)
        self.assertEqual(len(self.kitaru.runs), 1)
        changed = self.start(body | {"n": 4})
        self.assertEqual(changed.status_code, 409, changed.text)
        self.assertEqual(changed.json()["detail"], "This Idempotency-Key was already used with different Loop settings.")

    def test_the_openapi_contract_has_new_settings_and_a_projection_on_both_start_responses(self):
        schema = self.api.app.openapi()
        body_schema = schema["paths"][LOOPS]["post"]["requestBody"]["content"]["application/json"]["schema"]
        start = schema["components"]["schemas"][body_schema["$ref"].rsplit("/", 1)[-1]]
        self.assertLessEqual({"n", "k", "target", "max_experiments"}, start["properties"].keys())
        self.assertIn("max_experiments", start["required"])
        self.assertNotIn("n", start["required"])
        self.assertNotIn("target", start["required"])
        self.assertEqual(start["properties"]["rigor"]["default"], "medium")
        for removed in ("required_consecutive_greens", "max_runs"):
            self.assertNotIn(removed, start["properties"])
        for status in ("200", "201"):
            response = schema["paths"][LOOPS]["post"]["responses"][status]["content"]["application/json"]["schema"]
            self.assertEqual(response, {"$ref": "#/components/schemas/LoopStarted"})
        self.assertIn("worst_case", schema["components"]["schemas"]["LoopStarted"]["required"])
        self.assertEqual(set(schema["components"]["schemas"]["WorstCase"]["properties"]), {"runs", "estimated_cost_usd"})
