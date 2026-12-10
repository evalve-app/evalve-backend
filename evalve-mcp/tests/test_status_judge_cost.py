"""These tests check the spend line of evalve_loop_status, because the Teammate reads there how much of the spend is
the Judge cost estimate."""

import json
import unittest

from helpers import FakeBackend, answer, session

SPEND = {"recorded_usd": "1.20", "accounted_usd": "1.20", "repriced_usd": "0.90", "budget_usd": "5.00"}
STATUS = {"loop_id": "loop-1", "status": "running", "warnings": []}


async def text_lines(status: dict) -> list[str]:
    async with session(FakeBackend(answer(body=status))) as client:
        result = await client.call_tool("evalve_loop_status", {"loop_id": "loop-1"})
    body, *rest = [block.text for block in result.content]
    assert json.loads(body) == status, "the first block is the backend JSON, with no change"
    return "\n".join(rest).split("\n")


class StatusJudgeCostTest(unittest.IsolatedAsyncioTestCase):
    async def test_metered_and_estimated_judge_spend_are_shown_separately(self):
        spend = SPEND | {"judge_recorded_usd": "0.10", "judge_estimate_usd": "0.30"}
        self.assertIn("Spent $1.20 of $5.00 (includes $0.10 metered Judge cost and $0.30 Judge cost estimate)",
                      await text_lines(STATUS | {"spend": spend}))

    async def test_a_loop_with_a_judge_estimate_says_how_much_of_the_spend_it_is(self):
        spend = SPEND | {"judge_estimate_usd": "0.30", "judge_cost_unknown": []}
        self.assertIn("Spent $1.20 of $5.00 (includes $0.30 Judge cost estimate)",
                      await text_lines(STATUS | {"spend": spend}))

    async def test_a_judge_estimate_under_a_cent_keeps_its_digits(self):
        spend = SPEND | {"judge_estimate_usd": "0.0042"}
        self.assertIn("Spent $1.20 of $5.00 (includes $0.0042 Judge cost estimate)",
                      await text_lines(STATUS | {"spend": spend}))

    async def test_an_unknown_judge_is_left_to_the_warnings_and_not_said_again(self):
        warning = ("Judge cost is not included for evaluator policy@1: its model or price is unknown. "
                   "To include it, set `judge_models` or `judge_estimate_usd` when you start the next Loop.")
        spend = SPEND | {"judge_estimate_usd": "0", "judge_cost_unknown": ["policy@1"]}
        lines = await text_lines(STATUS | {"spend": spend, "warnings": [warning]})
        self.assertIn("Spent $1.20 of $5.00", lines)
        self.assertFalse([line for line in lines if "policy@1" in line or "Judge" in line])

    async def test_a_loop_stored_before_judge_pricing_gets_no_judge_text(self):
        lines = await text_lines(STATUS | {"spend": SPEND | {"budget_usd": "5"}})
        self.assertIn("Spent $1.20 of $5.00", lines)
        self.assertFalse([line for line in lines if "Judge" in line])

    async def test_a_status_with_no_spend_gets_no_spend_line(self):
        async with session(FakeBackend(answer(body=STATUS))) as client:
            result = await client.call_tool("evalve_loop_status", {"loop_id": "loop-1"})
        self.assertFalse([block for block in result.content if "Spent" in block.text])
