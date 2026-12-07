"""Recover model-call costs from Kitaru usage and the bundled price catalog."""

from datetime import UTC, datetime
from decimal import Decimal

from genai_prices import Usage, calc_price

from evalve_backend.loop_rules import SessionCost, dollars

# Add an exact model name with Decimal USD rates per million input, output and cached-input tokens.
MODEL_PRICES: dict[str, tuple[Decimal, Decimal, Decimal]] = {}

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
               started_at: str | None = None) -> Decimal | None:
    if not model or not tokens:
        return None
    input_tokens = tokens.get("input_tokens")
    output_tokens = tokens.get("output_tokens")
    cache_read_tokens = tokens.get("cached_input_tokens")
    if cache_read_tokens is None:
        cache_read_tokens = 0
    if any(type(count) is not int or count < 0 for count in (input_tokens, output_tokens, cache_read_tokens)):
        return None
    if cache_read_tokens > input_tokens:
        return None

    if model in MODEL_PRICES:
        input_rate, output_rate, cache_read_rate = MODEL_PRICES[model]
        return ((input_tokens - cache_read_tokens) * input_rate + output_tokens * output_rate
                + cache_read_tokens * cache_read_rate) / 1_000_000

    usage = Usage(input_tokens=input_tokens, output_tokens=output_tokens, cache_read_tokens=cache_read_tokens)
    provider_id = PROVIDER_IDS.get((provider or "").strip().casefold())
    options = {"provider_id": provider_id} if provider_id else {}
    try:
        timestamp = datetime.fromisoformat(started_at) if started_at else None
    except ValueError:
        timestamp = None
    if timestamp is not None and timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=UTC)
    try:
        return calc_price(usage, model, genai_request_timestamp=timestamp, **options).total_price
    except LookupError:
        return None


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
