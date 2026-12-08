"""Preflight against the fake Kitaru: what it stores, and each setup it refuses before anything is spent."""

import unittest
from decimal import Decimal

import httpx

from evalve_backend import loop_rules
from evalve_backend.auth import Account
from evalve_backend.auth import Credential
from evalve_backend.kitaru_api import KitaruApi, KitaruTransient
from evalve_backend.loop_steps import PreflightRejected
from evalve_backend.preflight import preflight, run_spec_hash
from fake_kitaru import (
    AGENT_ID, AGENT_VERSION_ID, COHORT_VERSION_ID, EVALUATOR_ID, EVALUATOR_VERSION_ID, FakeKitaru,
)
from helpers import KITARU_URL, REFRESHED_JUDGE, TOKEN, refreshed_catalog

AUTHORIZATION = f"Bearer {TOKEN}"
ACCOUNT = Account(id="account-1", name="jack")


def config(**changes) -> dict:
    form = {
        "name": "Support loop", "cohort_version_id": COHORT_VERSION_ID,
        "evaluators": [{"ref": "policy@1", "params": {"strict": True}}],
        "tool_policy": {"default": {"type": "replay"}}, "allowed_changes": ["system_prompt"],
        "n": 2, "k": 2, "max_experiments": 6, "budget_usd": "2.00",
    }
    return loop_rules.validate_config(form | changes)


class PreflightTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.kitaru = FakeKitaru(AUTHORIZATION)

    async def run_preflight(self, **changes):
        async with httpx.AsyncClient(base_url=KITARU_URL, transport=self.kitaru.transport()) as client:
            return await preflight(KitaruApi(client, Credential.bearer(AUTHORIZATION)), config(**changes), ACCOUNT, KITARU_URL)

    async def refused(self, message: str, **changes):
        with self.assertRaises(PreflightRejected) as caught:
            await self.run_preflight(**changes)
        self.assertIn(message, str(caught.exception))

    async def test_a_runnable_setup_is_stored_with_the_first_run(self):
        self.kitaru.evaluators[EVALUATOR_ID]["provider"] = "custom"
        prepared = await self.run_preflight()
        checked = prepared.preflight
        self.assertEqual(prepared.agent_id, AGENT_ID)
        self.assertEqual((checked["agent_version"], checked["agent_version_id"]), (f"{AGENT_ID}@2", AGENT_VERSION_ID))
        self.assertEqual(checked["run_spec_hash"], run_spec_hash(self.kitaru.agent_versions[AGENT_VERSION_ID]))
        self.assertEqual(checked["members"], {"recorded-1": "Case 1", "recorded-2": "Case 2"})
        self.assertEqual(checked["member_order"], ["recorded-1", "recorded-2"])
        self.assertEqual(checked["evaluators"], ["policy@1"])
        self.assertEqual(checked["evaluator_providers"], {"policy@1": "custom"})
        self.assertEqual(checked["evaluator_specs"], [{
            "evaluator": "policy", "version": 1, "version_id": EVALUATOR_VERSION_ID,
            "params": {"strict": True}, "connection_id": None,
        }])
        self.assertEqual(checked["control_estimate_usd"], "0.10")
        self.assertNotIn("control_model", checked)
        self.assertEqual(checked["requested_by"], {"id": "account-1", "name": "jack"})
        plan = prepared.first_run
        self.assertEqual((plan.estimated_cost_usd, plan.cohort_version_id, plan.agent_version_id),
                         (Decimal("0.10"), COHORT_VERSION_ID, AGENT_VERSION_ID))

    async def test_judge_cost_is_added_to_the_control_estimate(self):
        prepared = await self.run_preflight(judge_models={"policy@1": "gpt-4o"})
        self.assertGreater(prepared.first_run.estimated_cost_usd, Decimal("0.10"))
        self.assertEqual(prepared.preflight["judge_cost_unknown"], [])

    async def test_unpriced_judge_keeps_the_control_estimate_and_records_its_reference(self):
        prepared = await self.run_preflight(judge_models={"policy@1": "unknown-model"})
        self.assertEqual(prepared.first_run.estimated_cost_usd, Decimal("0.10"))
        self.assertEqual(prepared.preflight["judge_cost_unknown"], ["policy@1"])
        self.assertEqual(prepared.preflight["warnings"], [
            "Judge cost is not included for evaluator policy@1: its model or price is unknown. "
            "To include it, set `judge_models` or `judge_estimate_usd` when you start the next Loop.",
        ])

    async def test_a_typesafe_provider_with_capitals_keeps_the_typesafe_model_and_is_priced(self):
        self.kitaru.evaluators[EVALUATOR_ID]["provider"] = "TypeSafe"
        prepared = await self.run_preflight()
        self.assertEqual(prepared.preflight["judge_default_models"], {"policy@1": "jev-1.14.0"})
        self.assertEqual(prepared.preflight["judge_cost_unknown"], [])
        self.assertGreater(prepared.first_run.estimated_cost_usd, Decimal("0.10"))

    async def test_judge_is_priced_from_the_refreshed_catalog(self):
        before = await self.run_preflight(judge_models={"policy@1": REFRESHED_JUDGE})
        self.assertEqual(before.preflight["judge_cost_unknown"], ["policy@1"])
        with refreshed_catalog():
            after = await self.run_preflight(judge_models={"policy@1": REFRESHED_JUDGE})
        self.assertEqual(after.preflight["judge_cost_unknown"], [])
        self.assertGreater(after.first_run.estimated_cost_usd, before.first_run.estimated_cost_usd)

    async def test_rigor_defaults_and_independent_overrides(self):
        for settings, expected in (
            ({"n": None, "k": None}, (5, 2)),
            ({"rigor": "low", "n": 2, "k": None}, (2, 1)),
            ({"rigor": "high", "n": None, "k": 2}, (10, 2)),
            ({"rigor": "high", "n": 8, "k": 2}, (8, 2)),
        ):
            with self.subTest(settings=settings):
                checked = (await self.run_preflight(**settings)).preflight
                self.assertEqual((checked["n"], checked["k"]), expected)

    async def test_preflight_refuses_overrides_that_conflict_with_rigor_defaults(self):
        await self.refused("k (3) must not exceed n (2)", rigor="high", n=2, k=None)
        await self.refused("k (4) must not exceed n (3)", rigor="low", n=None, k=4)

    async def test_every_read_uses_the_callers_key(self):
        await self.run_preflight()
        self.assertTrue(self.kitaru.requests)
        self.assertEqual({r.headers["authorization"] for r in self.kitaru.requests}, {AUTHORIZATION})

    async def test_the_larger_of_the_recorded_and_the_supplied_estimate_is_used(self):
        self.assertEqual((await self.run_preflight(control_estimate_usd="0.30")).first_run.estimated_cost_usd, Decimal("0.30"))
        self.assertEqual((await self.run_preflight(control_estimate_usd="0.02")).first_run.estimated_cost_usd, Decimal("0.10"))

    async def test_a_supplied_estimate_covers_a_cohort_with_no_recorded_cost(self):
        for member in self.kitaru.members:
            self.kitaru.sessions[member]["cost"] = None
        await self.refused("Provide control_estimate_usd")
        self.assertEqual((await self.run_preflight(control_estimate_usd="0.25")).first_run.estimated_cost_usd, Decimal("0.25"))

    async def test_control_estimate_prices_missing_session_totals_from_model_call_nodes(self):
        for member in self.kitaru.members:
            self.kitaru.sessions[member].update(cost=None, llm_call_count=1)
            self.kitaru.session_nodes[member] = [{
                "node_type": "llm_call", "model": "gpt-4o", "model_provider": "openai",
                "tokens": {"input_tokens": 1_000, "output_tokens": 100},
            }]
        both_priced = (await self.run_preflight()).first_run.estimated_cost_usd
        self.assertGreater(both_priced, 0)
        self.kitaru.session_nodes["recorded-1"][0]["model"] = "unknown-model"
        self.assertEqual((await self.run_preflight()).first_run.estimated_cost_usd, both_priced)

    async def test_control_estimate_uses_the_mean_of_fully_priced_sessions_for_the_whole_cohort(self):
        self.kitaru.sessions["recorded-1"]["cost"] = None
        self.kitaru.session_nodes["recorded-1"] = [
            {"node_type": "llm_call", "cost": "0.90"}, {"node_type": "llm_call", "cost": None},
        ]
        self.assertEqual((await self.run_preflight()).first_run.estimated_cost_usd, Decimal("0.10"))
        self.assertEqual((await self.run_preflight(control_estimate_usd="0.12")).first_run.estimated_cost_usd, Decimal("0.12"))

    async def test_a_rejected_pricing_read_leaves_the_other_control_estimate_available(self):
        self.kitaru.sessions["recorded-1"]["cost"] = None
        self.kitaru.fail("GET", "/api/v1/sessions/recorded-1/nodes", 422)
        self.assertEqual((await self.run_preflight()).first_run.estimated_cost_usd, Decimal("0.10"))

        self.kitaru.sessions["recorded-2"]["cost"] = None
        for member in self.kitaru.members:
            self.kitaru.fail("GET", f"/api/v1/sessions/{member}/nodes", 422)
        self.assertEqual((await self.run_preflight(control_estimate_usd="0.25")).first_run.estimated_cost_usd,
                         Decimal("0.25"))

    async def test_preflight_leaves_the_supplied_baseline_selectors_for_settlement(self):
        prepared = await self.run_preflight(control_model="gpt-large", control_prompt="Answer the customer.")
        self.assertNotIn("control_model", prepared.preflight)
        self.assertNotIn("control_prompt", prepared.preflight)

    async def test_another_kitaru_server_is_refused_before_any_request(self):
        await self.refused("different Kitaru server", server_url="https://other.example.test")
        self.assertEqual(self.kitaru.requests, [])
        await self.run_preflight(server_url=KITARU_URL)

    async def test_a_missing_cohort_version_is_refused(self):
        del self.kitaru.cohort_versions[COHORT_VERSION_ID]
        await self.refused("cohort version was not found")

    async def test_an_incomplete_cohort_is_refused(self):
        self.kitaru.cohort_versions[COHORT_VERSION_ID]["session_count"] = 3
        await self.refused("complete nonempty cohort")

    async def test_mixed_recorded_versions_need_an_agent_version(self):
        self.kitaru.sessions["recorded-1"]["agent_version_id"] = "agent-version-1"
        await self.refused("Set agent_version")
        await self.refused("Provide control_estimate_usd", agent_version=f"{AGENT_ID}@2")
        for ref in ("support-bot@2", f"{AGENT_ID}@2"):
            with self.subTest(ref):
                prepared = await self.run_preflight(agent_version=ref, control_estimate_usd="0.10")
                self.assertEqual(prepared.preflight["agent_version_id"], AGENT_VERSION_ID)

    async def test_an_agent_version_of_another_agent_or_number_is_refused(self):
        await self.refused("belongs to the cohort's agent", agent_version="other-bot@2")
        await self.refused("support-bot@9 was not found", agent_version="support-bot@9")

    async def test_a_version_without_a_run_spec_is_refused(self):
        self.kitaru.agent_versions[AGENT_VERSION_ID]["run_spec"] = None
        await self.refused("runnable agent_version")

    async def test_a_version_that_cannot_apply_overrides_or_tool_policies_is_refused(self):
        capabilities = self.kitaru.agent_versions[AGENT_VERSION_ID]["run_spec"]["runtime_capabilities"]
        capabilities["overrides"] = False
        await self.refused("cannot apply prompt or model overrides")
        capabilities["overrides"], capabilities["tool_policies"] = True, False
        await self.refused("cannot apply the configured tool policy")

    async def test_a_missing_evaluator_or_version_is_refused(self):
        await self.refused("Evaluator version policy@4 was not found", evaluators=[{"ref": "policy@4"}])
        del self.kitaru.evaluators[EVALUATOR_ID]
        await self.refused("Evaluator policy was not found")

    async def test_an_evaluator_of_another_agent_is_refused(self):
        self.kitaru.evaluators[EVALUATOR_ID]["agent_id"] = "agent-2"
        await self.refused("belongs to a different agent")

    async def test_kitaru_that_cannot_answer_is_transient(self):
        self.kitaru.fail("GET", r"/api/v1/sessions", 503)
        with self.assertRaises(KitaruTransient):
            await self.run_preflight()

    async def test_a_refused_read_explains_itself(self):
        self.kitaru.fail("GET", r"/api/v1/sessions", 422, "Invalid filter field.")
        await self.refused("Invalid filter field.")


if __name__ == "__main__":
    unittest.main()
