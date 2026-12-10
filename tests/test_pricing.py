import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import httpx2
from genai_prices import UpdatePrices, Usage, calc_price, update_prices
from genai_prices.data_snapshot import get_snapshot

from evalve_backend.__main__ import PRICE_REFRESH_SECONDS, main
from evalve_backend.pricing import MODEL_PRICES, fill_session_cost, judge_cost, judge_model, judge_tokens, price_call, recorded_judge_cost
from helpers import REFRESHED_JUDGE, refreshed_catalog

TOKENS = {"input_tokens": 1_000, "output_tokens": 100, "cached_input_tokens": 200}
CALL = {"node_type": "llm_call", "model": "gpt-4o", "model_provider": "openai", "tokens": TOKENS}


class PriceRefreshTest(unittest.TestCase):
    def test_backend_starts_a_daily_updater_and_stops_it_on_exit(self):
        settings = SimpleNamespace(host="127.0.0.1", port=8100)
        with (
            patch("sys.argv", ["evalve-backend"]),
            patch("evalve_backend.__main__.Settings.from_environment", return_value=settings),
            patch("evalve_backend.__main__.wait_for_database"),
            patch("evalve_backend.__main__.migrate", return_value=[]),
            patch("evalve_backend.__main__.create_app") as create_app,
            patch("evalve_backend.__main__.UpdatePrices") as update_prices,
            patch("evalve_backend.__main__.uvicorn.run") as serve,
        ):
            updater = update_prices.return_value
            serve.side_effect = lambda *args, **kwargs: updater.__enter__.assert_called_once()
            self.assertEqual(main(), 0)
        update_prices.assert_called_once_with(update_interval=86_400)
        serve.assert_called_once_with(create_app.return_value, host=settings.host, port=settings.port)
        updater.__exit__.assert_called_once_with(None, None, None)


class OfflineUpdate(UpdatePrices):
    """The real background updater, with a price server that cannot be reached."""

    def fetch(self):
        raise httpx2.ConnectError("price server unreachable")


class PriceRefreshFailureTest(unittest.TestCase):
    evaluator = {"ref": "policy@1", "provider": "typesafe"}

    def fail_one_fetch(self):
        updater = OfflineUpdate(update_interval=PRICE_REFRESH_SECONDS)
        with self.assertLogs("genai-prices", "ERROR"), updater:
            with self.assertRaises(httpx2.ConnectError):
                updater.wait(timeout=5)
            thread = update_prices._shared_updater.thread
        if thread is not None:
            thread.join(timeout=5)

    def test_a_failed_fetch_keeps_the_bundled_catalog(self):
        bundled = get_snapshot()
        self.fail_one_fetch()
        self.assertIs(get_snapshot(), bundled)
        self.assertEqual(judge_model(self.evaluator, None, {}), "jev-1.14.0")
        self.assertIsNotNone(price_call("gpt-4o", "openai", TOKENS))

    def test_a_failed_fetch_keeps_the_last_successful_catalog(self):
        with refreshed_catalog() as fetched:
            self.fail_one_fetch()
            self.assertIs(get_snapshot(), fetched)
            self.assertEqual(judge_model(self.evaluator, None, {}), REFRESHED_JUDGE)
            self.assertGreater(judge_cost({}, self.evaluator, None, {}), 0)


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

    def test_a_typesafe_provider_with_capitals_or_spaces_gets_the_typesafe_model(self):
        for provider in ("TypeSafe", " typesafe ", "TYPESAFE"):
            with self.subTest(provider=provider):
                evaluator = {"ref": "policy@1", "provider": provider}
                self.assertEqual(judge_model(evaluator, None, {}), judge_model(self.evaluator, None, {}))
                self.assertIsNotNone(judge_model(evaluator, None, {}))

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

    def test_an_llm_provider_marks_a_judge_without_a_model(self):
        evaluator = {"ref": "professional@1", "provider": "openai"}
        self.assertEqual(judge_cost({}, evaluator, None, {"judge_estimate_usd": "0.002"}), Decimal("0.002"))
        self.assertIsNone(judge_cost({}, evaluator, None, {}))
        session = {"tokens": TOKENS, "llm_call_count": 1}
        self.assertEqual(judge_cost(session, evaluator, {"model": "gpt-4o"}, {}),
                         price_call("gpt-4o", "openai", judge_tokens(session)))

    def test_a_named_model_without_a_rate_uses_the_flat_estimate_or_has_unknown_cost(self):
        params = {"model": "unknown-model"}
        self.assertEqual(judge_cost({}, self.evaluator, params, {"judge_estimate_usd": "0.002"}), Decimal("0.002"))
        self.assertIsNone(judge_cost({}, self.evaluator, params, {}))

    def test_a_priced_model_ignores_the_flat_estimate(self):
        session = {"tokens": TOKENS, "llm_call_count": 1}
        cost = judge_cost(session, self.evaluator, {"model": "gpt-4o"}, {"judge_estimate_usd": "0.002"})
        self.assertEqual(cost, price_call("gpt-4o", "typesafe", judge_tokens(session)))


class PricingTest(unittest.TestCase):
    def test_zero_token_judge_calls_keep_known_request_fees_and_flag_missing_token_usage(self):
        empty = {"input_tokens": 0, "output_tokens": 0}
        token_call = empty | {"provider": "openai", "model": "gpt-4.1"}
        request_only = empty | {"provider": "openrouter", "model": "parallel/decisions-fast"}
        mixed_rates = empty | {"provider": "perplexity", "model": "sonar"}
        for call, expected in ((token_call, (0, 1)), (request_only, (Decimal("0.001"), 0)),
                               (mixed_rates, (Decimal("0.012"), 1))):
            with self.subTest(model=call["model"]):
                self.assertEqual(recorded_judge_cost([call], None), expected)
        cheap_call = token_call | {"input_tokens": 1}
        self.assertEqual(recorded_judge_cost([token_call, cheap_call], None), (Decimal("0.000002"), 1))

    def test_reported_cache_writes_use_the_provider_write_price(self):
        call = {"provider": "anthropic", "model": "claude-sonnet-4-5", "input_tokens": 100000,
                "cache_write_input_tokens": 100000, "output_tokens": 1000}
        self.assertEqual(recorded_judge_cost([call], None), (Decimal("0.390"), 0))
        mixed = call | {"cached_input_tokens": 10000, "input_tokens": 120000, "cache_write_1h_input_tokens": 40000}
        # 10k ordinary inputs, 10k reads, 60k standard writes, 40k hourly writes and 1k outputs.
        self.assertEqual(recorded_judge_cost([mixed], None), (Decimal("0.513"), 0))
        self.assertEqual(recorded_judge_cost([call | {"cache_write_1h_input_tokens": 100001}], None), (0, 1))
        # The override has no cache-write price, so a metered write still uses the catalog.
        with patch.dict(MODEL_PRICES, {call["model"]: (Decimal("1"), Decimal("2"), Decimal("1"))}):
            self.assertEqual(recorded_judge_cost([call], None), (Decimal("0.390"), 0))

    def test_reported_judge_calls_use_the_billing_providers_catalog_price(self):
        usage = Usage(input_tokens=1000000, output_tokens=100000)
        call = {"provider": "Cerebras", "model": "gpt-oss-120b",
                "input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens}
        expected = calc_price(usage, call["model"], provider_id="cerebras").total_price
        self.assertEqual(recorded_judge_cost([call], None), (expected, 0))
        self.assertEqual(recorded_judge_cost([call | {"provider": "unknown-proxy"}], None), (0, 1))

    def test_reported_judge_calls_recognize_provider_aliases(self):
        call = {"provider": "gemini", "model": "gemini-2.5-flash", **TOKENS}
        expected = price_call(call["model"], "google", TOKENS)
        self.assertIsNotNone(expected)
        self.assertEqual(recorded_judge_cost([call], None), (expected, 0))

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
