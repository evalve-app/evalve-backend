"""Resolve the Loop baseline from recorded Control Replay nodes."""

from collections.abc import Iterable
import re


class ControlBaselineError(ValueError):
    """The Control Replays cannot establish the Loop baseline."""


def _recorded_prompt(node: dict) -> str:
    pointer = node.get("system_prompt_selector")
    if not isinstance(pointer, str) or (pointer and not pointer.startswith("/")):
        return ""

    value = node.get("inputs")
    for token in pointer.split("/")[1:]:
        if re.search(r"~(?![01])", token):
            return ""
        key = token.replace("~1", "/").replace("~0", "~")
        if isinstance(value, dict):
            value = value.get(key)
        elif isinstance(value, list) and re.fullmatch(r"0|[1-9][0-9]*", key):
            try:
                value = value[int(key)]
            except (IndexError, ValueError):
                return ""
        else:
            return ""
    return value.strip() if isinstance(value, str) else ""


def recorded_calls(nodes: Iterable[dict]) -> Iterable[tuple[str, str | None, str | None]]:
    """Read the prompt, requested model and optional component label from each eligible call."""
    for node in nodes:
        if node.get("node_type") != "llm_call" or not (prompt := _recorded_prompt(node)):
            continue
        model = node.get("requested_model")
        attributes = node.get("attributes")
        component = attributes.get("gen_ai.agent.name") if isinstance(attributes, dict) else None
        yield (
            prompt,
            model if isinstance(model, str) and model.strip() else None,
            component if isinstance(component, str) and component.strip() else None,
        )


def resolve_control_baseline(
    nodes: Iterable[dict], *, control_prompt: str | None = None, control_model: str | None = None,
) -> tuple[str, str]:
    """Return the unique recorded (system prompt, requested model) matching the start selectors."""
    observed_prompts: set[str] = set()
    pairs: set[tuple[str, str]] = set()
    for prompt, model, _component in recorded_calls(nodes):
        observed_prompts.add(prompt)
        if model is not None:
            pairs.add((prompt, model))

    if not observed_prompts:
        raise ControlBaselineError("No Control Replay recorded a nonblank system prompt.")
    if not pairs:
        raise ControlBaselineError(
            "No Control Replay recorded a requested model with a usable system prompt. "
            f"Observed prompts: {sorted(observed_prompts)!r}."
        )

    selected_prompt = control_prompt.strip() if control_prompt is not None else None
    matches = [
        (prompt, model) for prompt, model in pairs
        if (selected_prompt is None or selected_prompt == prompt)
        and (control_model is None or control_model == model)
    ]
    if len(matches) == 1:
        return matches[0]

    reason = "The Control baseline is ambiguous." if matches else "No recorded Control pair matches the selection."
    raise ControlBaselineError(f"{reason} Observed (system prompt, requested model) pairs: {sorted(pairs)!r}.")
