"""Recover model-call costs from Kitaru usage and the bundled price catalog."""

import re
from datetime import UTC, datetime
from decimal import Decimal

from genai_prices import Usage, calc_price
from genai_prices.data_snapshot import find_provider_by_id, get_snapshot
from genai_prices.types import ModelPrice

from evalve_backend.loop_rules import SessionCost, dollars

# Add an exact model name with Decimal USD rates per million input, output and cached-input tokens.
MODEL_PRICES: dict[str, tuple[Decimal, Decimal, Decimal]] = {}

# Tune these allowances using the live Judge cost check.
JUDGE_PROMPT_TOKENS = 1_000
JUDGE_OUTPUT_TOKENS = 300

PROVIDER_IDS = {
    "amazon": "aws",
    "anthropic": "anthropic",
    "aws": "aws",
    "azure": "azure",
    "bedrock": "aws",
    "gemini": "google",
    "google": "google",
    "openai": "openai",
    "vertex": "google",
}


def price_call(model: str | None, provider: str | None, tokens: dict | None, *,
               started_at: str | None = None, require_provider: bool = False) -> Decimal | None:
    cost, complete = _call_charge(model, provider, tokens, started_at=started_at, require_provider=require_provider)
    return cost if complete else None


def _call_charge(model: str | None, provider: str | None, tokens: dict | None, *,
                 started_at: str | None, require_provider: bool) -> tuple[Decimal, bool]:
    """Return the known charge and whether it covers the whole call."""
    if not model or not tokens:
        return Decimal(0), False
    input_tokens = tokens.get("input_tokens")
    output_tokens = tokens.get("output_tokens")
    cache_read_tokens = tokens.get("cached_input_tokens")
    if cache_read_tokens is None:
        cache_read_tokens = 0
    cache_write_tokens = tokens.get("cache_write_input_tokens", 0)
    cache_write_1h_tokens = tokens.get("cache_write_1h_input_tokens", 0)
    counts = (input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cache_write_1h_tokens)
    if any(type(count) is not int or count < 0 for count in counts):
        return Decimal(0), False
    if cache_read_tokens + cache_write_tokens > input_tokens or cache_write_1h_tokens > cache_write_tokens:
        return Decimal(0), False

    provider_key = (provider or "").strip().casefold()
    provider_id = PROVIDER_IDS.get(provider_key)
    if require_provider:
        # A usage report identifies the vendor that billed the call, even for a model offered by several.
        billed_provider = find_provider_by_id(get_snapshot().providers, provider_id or provider_key)
        if billed_provider is None:
            return Decimal(0), False
        provider_id = billed_provider.id

    # The three-rate overrides have no write price. The catalog can price the whole call when it includes writes.
    missing_judge_tokens = require_provider and input_tokens == output_tokens == 0
    if model in MODEL_PRICES and not cache_write_tokens:
        input_rate, output_rate, cache_read_rate = MODEL_PRICES[model]
        cost = ((input_tokens - cache_read_tokens) * input_rate + output_tokens * output_rate
                + cache_read_tokens * cache_read_rate) / 1_000_000
        return cost, not missing_judge_tokens

    usage = Usage(input_tokens=input_tokens, output_tokens=output_tokens, cache_read_tokens=cache_read_tokens,
                  cache_write_tokens=cache_write_tokens, cache_write_1h_tokens=cache_write_1h_tokens)
    options = {"provider_id": provider_id} if provider_id else {}
    try:
        timestamp = datetime.fromisoformat(started_at) if started_at else None
    except ValueError:
        timestamp = None
    if timestamp is not None and timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=UTC)
    try:
        quote = calc_price(usage, model, genai_request_timestamp=timestamp, **options)
    except LookupError:
        return Decimal(0), False
    if missing_judge_tokens:
        # A request fee is known even when the Judge supplies no usable token counts.
        fee = quote.model_price.requests_kcount
        return quote.total_price, fee is not None and quote.model_price == ModelPrice(requests_kcount=fee)
    return quote.total_price, True


def recorded_judge_cost(usage: list[dict], timestamp: str | None) -> tuple[Decimal, int]:
    """Return the subtotal of priced calls and the number of unpriced calls in the report."""
    total = Decimal(0)
    unpriced = 0
    for call in usage:
        cost, complete = _call_charge(call["model"], call["provider"], call,
                                      started_at=call.get("started_at") or timestamp, require_provider=True)
        total += cost
        if not complete:
            unpriced += 1
    return total, unpriced


def judge_tokens(session: dict) -> dict[str, int]:
    tokens = session.get("tokens") or {}
    input_tokens = tokens.get("input_tokens") or 0
    output_tokens = tokens.get("output_tokens") or 0
    call_count = max(1, session.get("llm_call_count") or 0)
    return {
        "input_tokens": 2 * input_tokens // call_count + output_tokens + JUDGE_PROMPT_TOKENS,
        "output_tokens": JUDGE_OUTPUT_TOKENS,
    }


def is_typesafe(provider: str | None) -> bool:
    """Compare the provider with case and spaces ignored, so that each check agrees on "TypeSafe"."""
    return (provider or "").strip().casefold() == "typesafe"


def _is_judge(evaluator: dict, cfg: dict) -> bool:
    """A Judge asks an LLM: its provider is TypeSafe or an LLM provider, or `judge_models` names its model.
    An evaluator registered with no provider, or another one, is deterministic."""
    provider = (evaluator.get("provider") or "").strip().casefold()
    return (evaluator.get("usage_reported", False) or is_typesafe(provider)
            or provider in PROVIDER_IDS or evaluator["ref"] in (cfg.get("judge_models") or {}))


def judge_model(evaluator: dict, params: dict | None, cfg: dict) -> str | None:
    """Resolve a Judge's pricing model using its evaluator reference and provider."""
    if not _is_judge(evaluator, cfg):
        return None
    override = (cfg.get("judge_models") or {}).get(evaluator["ref"])
    model = (params or {}).get("model")
    if override:
        return override
    if isinstance(model, str) and model.strip():
        return model
    if not is_typesafe(evaluator.get("provider")):
        return None
    return evaluator.get("default_model") or newest_jev()


def newest_jev() -> str | None:
    """The newest priced jev model in the live price catalog. Preflight keeps it for the Loop as the TypeSafe
    Judge's `default_model`, so a later catalog refresh does not change the model that a Loop prices."""
    versions = {
        tuple(map(int, model_info.id.removeprefix("jev-").split("."))): model_info.id
        for provider in get_snapshot().providers if provider.id == "typesafe"
        for model_info in provider.models
        if model_info.prices and re.fullmatch(r"jev-[0-9]+(?:\.[0-9]+)+", model_info.id)
    }
    return versions[max(versions)] if versions else None


def judge_cost(session: dict, evaluator: dict, params: dict | None, cfg: dict) -> Decimal | None:
    """Estimate the cost of one evaluation. None means a recognized Judge could not be priced. The flat
    `judge_estimate_usd` applies when the Judge has no model, or a model that the price catalog cannot price."""
    if not _is_judge(evaluator, cfg):
        return Decimal(0)
    model = judge_model(evaluator, params, cfg)
    if model is not None:
        cost = price_call(model, evaluator.get("provider"), judge_tokens(session))
        if cost is not None:
            return cost
    estimate = cfg.get("judge_estimate_usd")
    return dollars(estimate) if estimate is not None else None


def fill_session_cost(session: dict, nodes: list[dict]) -> SessionCost:
    """Keep both known subtotals even when the full cost cannot be recovered."""
    if session.get("cost") is not None:
        return SessionCost(dollars(session["cost"]), Decimal(0), complete=True)

    calls = [node for node in nodes if node.get("node_type") == "llm_call"]
    call_count = session.get("llm_call_count")
    if not calls:
        return SessionCost(Decimal(0), Decimal(0), complete=type(call_count) is int and call_count == 0)

    kitaru = Decimal(0)
    repriced = Decimal(0)
    complete = type(call_count) is not int or len(calls) >= call_count
    for call in calls:
        if call.get("cost") is not None:
            kitaru += dollars(call["cost"])
            continue
        price = price_call(call.get("model") or call.get("requested_model"), call.get("model_provider"),
                           call.get("tokens"), started_at=call.get("started_at"))
        if price is None:
            complete = False
        else:
            repriced += price
    return SessionCost(kitaru, repriced, complete)
