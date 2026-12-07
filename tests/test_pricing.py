import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from evalve_backend.pricing import MODEL_PRICES, fill_session_cost, judge_cost, judge_model, judge_tokens, price_call

TOKENS = {"input_tokens": 1_000, "output_tokens": 100, "cached_input_tokens": 200}
CALL = {"node_type": "llm_call", "model": "gpt-4o", "model_provider": "openai", "tokens": TOKENS}


class JudgePricingTest(unittest.TestCase):
    evaluator = {"ref": "policy@1", "provider": "typesafe"}

    def test_model_override_then_configured_model_then_newest_priced_jev(self):
        models = [
            SimpleNamespace(id=model_id, prices=prices)
            for model_id, prices in (
                ("jev-1.9.0", True), ("jev-1.14.0", True), ("jev-2.0.0", False), ("jev-latest", True)
            )
        ]
        snapshot = SimpleNamespace(providers=[SimpleNamespace(id="typesafe", models=models)])
        with patch("evalve_backend.pricing.get_snapshot", return_value=snapshot):
            self.assertEqual(judge_model(self.evaluator, {"model": "configured"}, {
                "judge_models": {"policy@1": "override"},
            }), "override")
            self.assertEqual(judge_model(self.evaluator, {"model": "configured"}, {}), "configured")
            self.assertEqual(judge_model(self.evaluator, None, {}), "jev-1.14.0")

    def test_deterministic_evaluator_has_no_judge_model_and_costs_zero(self):
        evaluator = {"ref": "policy@1", "provider": "custom"}
        self.assertIsNone(judge_model(evaluator, {"model": "gpt-4o"}, {}))
        self.assertEqual(judge_cost({}, evaluator, {"model": "gpt-4o"}, {"judge_estimate_usd": "0.002"}), 0)

    def test_custom_judge_prices_estimated_whole_token_counts(self):
        session = {"tokens": TOKENS, "llm_call_count": 3}
        evaluator = {"ref": "policy@1", "provider": "openai"}
        expected = {"input_tokens": 1766, "output_tokens": 300}
        self.assertEqual(judge_tokens(session), expected)
        self.assertEqual(judge_tokens({"tokens": TOKENS, "llm_call_count": 0}),
                         {"input_tokens": 3100, "output_tokens": 300})
        config = {"judge_models": {"policy@1": "gpt-4o"}}
        result = judge_cost(session, evaluator, None, config)
        self.assertGreater(result, 0)
        self.assertEqual(result, price_call("gpt-4o", "openai", expected))

    def test_flat_estimate_applies_when_no_model_can_be_resolved(self):
        with patch("evalve_backend.pricing.get_snapshot", return_value=SimpleNamespace(providers=[])):
            self.assertEqual(judge_cost({}, self.evaluator, None, {"judge_estimate_usd": "0.002"}), Decimal("0.002"))
            self.assertIsNone(judge_cost({}, self.evaluator, None, {}))

    def test_a_named_model_without_a_rate_has_unknown_cost(self):
        self.assertIsNone(judge_cost({}, self.evaluator, {"model": "unknown-model"}, {"judge_estimate_usd": "0.002"}))


class PricingTest(unittest.TestCase):
    def test_an_override_wins_and_cached_input_is_charged_at_its_own_rate(self):
        with patch.dict(MODEL_PRICES, {"gpt-4o": (Decimal("10"), Decimal("20"), Decimal("1"))}):
            self.assertEqual(price_call("gpt-4o", "openai", TOKENS), Decimal("0.0102"))

    def test_a_known_model_is_priced_with_a_known_or_unmapped_provider(self):
        price = price_call("gpt-4o", "openai", TOKENS)
        self.assertGreater(price, 0)
        for provider in ("OPENAI", "custom-proxy", None):
            with self.subTest(provider=provider):
                self.assertEqual(price_call("gpt-4o", provider, TOKENS), price)

    def test_a_call_without_a_known_model_or_billable_usage_is_unpriced(self):
        self.assertIsNone(price_call("unknown-model", "openai", TOKENS))
        self.assertIsNone(price_call("gpt-4o", "openai", None))
        self.assertIsNone(price_call("gpt-4o", "openai", {"input_tokens": 100}))

    def test_an_existing_session_total_takes_precedence_over_its_nodes(self):
        for cost in ("0", "0.42"):
            with self.subTest(cost=cost):
                result = fill_session_cost({"cost": cost}, [CALL])
                self.assertEqual((result.total, result.kitaru, result.repriced), (Decimal(cost), Decimal(cost), 0))

    def test_missing_node_cost_uses_the_requested_model_if_the_serving_model_is_absent(self):
        call = CALL | {"model": None, "requested_model": "gpt-4o", "cost": None}
        result = fill_session_cost({"cost": None}, [call, CALL | {"node_type": "tool_call", "cost": "0.9"}])
        self.assertGreater(result.repriced, 0)
        self.assertEqual((result.total, result.kitaru), (result.repriced, 0))

    def test_dated_catalog_rates_use_the_start_time_of_each_call(self):
        call = CALL | {"model": "claude-opus-4-6", "model_provider": "vertex",
                       "tokens": {"input_tokens": 300_000, "output_tokens": 1_000}}
        before = fill_session_cost({}, [call | {"started_at": "2026-03-12T12:00:00Z"}])
        after = fill_session_cost({}, [call | {"started_at": "2026-03-13T12:00:00Z"}])
        self.assertEqual(before.repriced, Decimal("3.0375"))
        self.assertEqual(after.repriced, Decimal("1.525"))

    def test_an_unpriced_call_leaves_the_total_unknown_and_preserves_both_known_subtotals(self):
        result = fill_session_cost({"cost": None}, [CALL | {"cost": "0.04"}, CALL, CALL | {"model": "unknown-model"}])
        self.assertIsNone(result.total)
        self.assertEqual(result.kitaru, Decimal("0.04"))
        self.assertGreater(result.repriced, 0)

    def test_an_empty_list_costs_zero_only_when_kitaru_reports_zero_calls(self):
        for session, expected in (({"llm_call_count": 0}, Decimal(0)), ({"llm_call_count": 1}, None), ({}, None)):
            with self.subTest(session=session):
                self.assertEqual(fill_session_cost(session, []).total, expected)

    def test_a_known_call_is_kept_when_the_session_reports_additional_calls(self):
        result = fill_session_cost({"llm_call_count": 2}, [CALL | {"cost": "0.04"}])
        self.assertIsNone(result.total)
        self.assertEqual(result.kitaru, Decimal("0.04"))
