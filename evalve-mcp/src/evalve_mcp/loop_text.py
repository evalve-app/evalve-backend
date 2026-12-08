"""The Rigor and the Target of a Loop status in words, for the status reply and the draft PR body.

The backend derives the Target (`setup.effective_target`); this text only reports it. A Loop stored before
Rigor has no `rigor` and has the absolute target "1.0".
"""

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

RIGOR_NAMES = {"low": "Low", "medium": "Medium", "high": "High"}


def rigor_and_target_lines(status: dict) -> list[str]:
    """Leave out a line whose values the status lacks, because a guessed Rigor or Target would mislead the Teammate."""
    setup = status.get("setup")
    if not isinstance(setup, dict):
        return []
    return [line for line in (rigor_text(setup), target_text(status)) if line is not None]


def rigor_text(setup: dict) -> str | None:
    """Give n and k with the Rigor, because an explicit n or k overrides the Rigor: "Rigor: Medium (n 5, k 2)"."""
    n, k = setup.get("n"), setup.get("k")
    if n is None or k is None:
        return None
    return f"Rigor: {RIGOR_NAMES.get(setup.get('rigor'), 'not recorded')} (n {n}, k {k})"


def target_text(status: dict) -> str | None:
    """Say the rule until the backend derives the number, because the Target is unknown before Control is scored."""
    setup = status.get("setup") or {}
    if setup.get("target") is not None:
        return f"Target: {_percent(setup['target'])} (absolute)"
    share = setup.get("improvement_over_control")
    if share is None:
        return None
    effective = setup.get("effective_target")
    if effective is None:
        return f"Target: Control + {_percent(share)} of the shortfall, set after the Control Experiment"
    control = _control_mean(status)
    control = "Control" if control is None else f"Control {_percent(_hundredths(control))}"
    return f"Target: {_percent(effective)} ({control} + {_percent(share)} of the shortfall)"


def _control_mean(status: dict) -> str | None:
    for experiment in status.get("experiments") or []:
        if isinstance(experiment, dict) and experiment.get("number") == 0:
            return experiment.get("mean")
    return None


def _hundredths(value) -> Decimal:
    """Round to hundredths, half up, because the backend rounds the Control mean so before it applies the rule."""
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _percent(value) -> str:
    """Drop trailing zeros, because the Teammate reads "50%" and "87.5%", not "50.00%"."""
    try:
        number = Decimal(str(value)) * 100
    except InvalidOperation:
        return str(value)
    text = f"{number:f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return f"{text}%"
