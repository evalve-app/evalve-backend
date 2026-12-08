"""These tests check the Rigor and Target lines of evalve_loop_status, because the Teammate reads the Target in
those words and a client parses the JSON block before them."""

import json
import unittest

from helpers import FakeBackend, answer, session

SETUP = {"name": "Refund policy", "rigor": "medium", "n": 5, "k": 2, "improvement_over_control": "0.5",
         "effective_target": None}
RUNNING = {"loop_id": "loop-1", "status": "running", "setup": SETUP,
           "experiments": [{"number": 0, "change": "Control", "mean": None}]}


def scored(mean: str, effective_target: str, **setup) -> dict:
    return RUNNING | {"setup": SETUP | {"effective_target": effective_target} | setup,
                      "experiments": [{"number": 0, "change": "Control", "mean": mean}]}


async def status_blocks(status: dict) -> list[str]:
    async with session(FakeBackend(answer(body=status))) as client:
        result = await client.call_tool("evalve_loop_status", {"loop_id": "loop-1"})
    return [block.text for block in result.content]


async def status_lines(status: dict) -> list[str]:
    body, lines = await status_blocks(status)
    assert json.loads(body) == status, "the first block is the backend JSON, with no change"
    return lines.split("\n")


class StatusRigorAndTargetTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_lines_are_a_second_content_block_so_the_first_block_stays_parseable_json(self):
        body, lines = await status_blocks(RUNNING)
        self.assertEqual(json.loads(body), RUNNING)
        self.assertTrue(lines.startswith("Rigor: "))

    async def test_before_the_control_experiment_is_scored_the_target_is_the_rule(self):
        self.assertEqual(await status_lines(RUNNING), [
            "Rigor: Medium (n 5, k 2)",
            "Target: Control + 50% of the shortfall, set after the Control Experiment",
        ])

    async def test_after_the_control_experiment_is_scored_the_target_is_the_number_with_the_rule(self):
        self.assertEqual(await status_lines(scored("0.6200", "0.81")), [
            "Rigor: Medium (n 5, k 2)", "Target: 81% (Control 62% + 50% of the shortfall)",
        ])
        lines = await status_lines(scored("0.1000", "0.78", improvement_over_control="0.75", rigor="high", n=10, k=3))
        self.assertEqual(lines, ["Rigor: High (n 10, k 3)", "Target: 78% (Control 10% + 75% of the shortfall)"])

    async def test_the_control_mean_in_the_target_is_rounded_to_hundredths_half_up_as_the_backend_does(self):
        lines = await status_lines(scored("0.6250", "0.82"))
        self.assertEqual(lines[1], "Target: 82% (Control 63% + 50% of the shortfall)")

    async def test_an_absolute_target_says_absolute(self):
        setup = SETUP | {"rigor": "low", "n": 3, "k": 1, "target": "0.9", "improvement_over_control": None,
                         "effective_target": "0.9"}
        self.assertEqual(await status_lines(RUNNING | {"setup": setup}), [
            "Rigor: Low (n 3, k 1)", "Target: 90% (absolute)",
        ])
        setup |= {"target": "0.875", "effective_target": "0.875"}
        self.assertEqual((await status_lines(RUNNING | {"setup": setup}))[1], "Target: 87.5% (absolute)")

    async def test_an_absolute_target_keeps_each_digit_that_the_backend_sent(self):
        setup = SETUP | {"target": "0.99999999999999999999999999999", "improvement_over_control": None}
        self.assertEqual((await status_lines(RUNNING | {"setup": setup}))[1],
                         "Target: 99.999999999999999999999999999% (absolute)")

    async def test_a_number_with_a_large_exponent_stays_in_scientific_notation_so_the_reply_stays_small(self):
        setup = SETUP | {"target": "1E-999999999", "improvement_over_control": None}
        self.assertEqual((await status_lines(RUNNING | {"setup": setup}))[1], "Target: 1E-999999997% (absolute)")
        setup = SETUP | {"effective_target": "0.81", "improvement_over_control": "5E-1000000"}
        self.assertEqual((await status_lines(RUNNING | {"setup": setup}))[1],
                         "Target: 81% (Control + 5E-999998% of the shortfall)")

    async def test_a_loop_stored_before_rigor_keeps_its_absolute_target_of_100_percent(self):
        setup = {"name": "Refund policy", "n": 5, "k": 3, "target": "1.0"}
        self.assertEqual(await status_lines(RUNNING | {"setup": setup}), [
            "Rigor: not recorded (n 5, k 3)", "Target: 100% (absolute)",
        ])


if __name__ == "__main__":
    unittest.main()
