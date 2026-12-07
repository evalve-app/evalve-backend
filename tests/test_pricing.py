import unittest
from decimal import Decimal
from unittest.mock import patch

from evalve_backend.pricing import MODEL_PRICES, fill_session_cost, price_call

TOKENS = {"input_tokens": 1_000, "output_tokens": 100, "cached_input_tokens": 200}
CALL = {"node_type": "llm_call", "model": "gpt-4o", "model_provider": "openai", "tokens": TOKENS}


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
