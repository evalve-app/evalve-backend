"""This module puts the Rigor and the Target of a Loop status in words, so that the status reply and the draft PR
body say them the same way. It also puts the spend in words for the status reply.

The backend derives the Target (`setup.effective_target`), so this text only reports it. A Loop stored before
Rigor has no `rigor` and has the absolute target "1.0".
"""

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

RIGOR_NAMES = {"low": "Low", "medium": "Medium", "high": "High"}
# The backend accepts a decimal string such as "1E-999999999". Past this exponent, fixed-point text would be huge.
MAX_FIXED_POINT_EXPONENT = 30


def status_lines(status: dict) -> list[str]:
    """Leave out a line whose values the status lacks, because a guessed value would mislead the Teammate."""
    setup = status.get("setup")
    lines = (rigor_text(setup), target_text(status)) if isinstance(setup, dict) else ()
    return [line for line in (*lines, spend_text(status)) if line is not None]


def spend_text(status: dict) -> str | None:
    """Say how much of the spend is the Judge estimate: "Spent $1.20 of $5.00 (includes $0.30 Judge cost estimate)".

    A Loop with no Judge estimate, or one stored before Judge pricing, gets no Judge text. The status `warnings` name
    each Judge whose cost is not included, so this line does not repeat them.
    """
    spend = status.get("spend")
    if not isinstance(spend, dict) or spend.get("accounted_usd") is None or spend.get("budget_usd") is None:
        return None
    text = f"Spent {_dollars(spend['accounted_usd'])} of {_dollars(spend['budget_usd'])}"
    judges = spend.get("judge_estimate_usd")
    if judges is not None and _is_positive(judges):
        text += f" (includes {_dollars(judges)} Judge cost estimate)"
    return text


def _is_positive(value) -> bool:
    try:
        return Decimal(str(value)) > 0
    except (InvalidOperation, TypeError):
        return False


def _dollars(value) -> str:
    """Give cents at least, and each smaller digit the backend sent, because a Judge estimate can be under a cent."""
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError):
        return f"${value}"
    if not amount.is_finite():
        return f"${value}"
    sign, digits, exponent = amount.as_tuple()
    if abs(exponent) > MAX_FIXED_POINT_EXPONENT:
        return f"${amount}"
    if exponent > -2:
        amount = amount.quantize(Decimal("0.01"))
    return f"${amount:f}"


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
    """Shift the exponent and drop trailing zeros, because a multiplication would round at the context precision.

    The Teammate then reads "50%" and "87.5%", with each digit that the backend sent and no "50.00%". A number
    with a large exponent stays in scientific notation, because its fixed-point text grows with the exponent.
    """
    try:
        sign, digits, exponent = Decimal(str(value)).as_tuple()
        number = Decimal((sign, digits, exponent + 2))
    except (InvalidOperation, TypeError):
        return str(value)
    if abs(exponent + 2) > MAX_FIXED_POINT_EXPONENT:
        return f"{number}%"
    text = f"{number:f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return f"{text}%"
