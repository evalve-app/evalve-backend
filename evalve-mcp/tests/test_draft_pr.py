"""These tests check the draft PR instruction of the Loop status and the tool that reports the draft PR, because
the coding agent makes the PR from that instruction alone."""

import json
import unittest

import httpx

from helpers import FakeBackend, answer, session, text

ACCOUNT = {"id": "account-1", "name": "alyssa"}
COMMIT = "a" * 40
CONTROL_PROMPT = "You are a tutor. Answer in one line."
WINNING_PROMPT = "You are a tutor. Answer in one line and cite the policy."

CONTROL_MODEL = "gpt-4o-mini"
WINNER_OVERRIDE = {"system_prompt": WINNING_PROMPT, "model": CONTROL_MODEL}

PASSED = {
    "loop_id": "loop-1", "name": "Refund policy", "agent_id": "agent-1", "agent_name": "studybot",
    "status": "completed", "outcome": "passed", "owner_account_id": "account-1", "source_commit": COMMIT,
    "draft_pr": None,
    "setup": {
        "name": "Refund policy", "draft_pr": True, "agent_version": "version-7", "cohort_version_id": "cohort-1",
        "control_prompt": CONTROL_PROMPT, "target": "1.0", "evaluators": [{"ref": "policy"}, {"ref": "tone"}],
    },
    # The backend gives each new Experiment the full prompt and model pair: the edit and the Control value.
    "winner": {"experiment": 2, "mean": "1.0000", "confirmation_mean": "1.0000", "override": WINNER_OVERRIDE},
    "experiments": [
        {"number": 0, "change": "Control", "mean": "0.5000", "override": {},
         "sessions": [{"session_id": "s-1"}, {"session_id": "s-2"}],
         "runs": [{"number": 1, "agent_version_id": "version-id-7"}]},
        {"number": 1, "change": "Say the policy name.", "mean": "0.7500", "base_experiment": 0,
         "override": {"system_prompt": "Say the policy name.", "model": CONTROL_MODEL},
         "proposed_edit": {"system_prompt": "Say the policy name."}},
        {"number": 2, "change": "Cite the policy.", "mean": "1.0000", "base_experiment": 1,
         "override": WINNER_OVERRIDE, "proposed_edit": {"system_prompt": WINNING_PROMPT}},
    ],
}


def with_(**changes) -> dict:
    return PASSED | changes


async def status_blocks(*script) -> tuple[list[str], FakeBackend]:
    fake = FakeBackend(*script)
    async with session(fake) as client:
        result = await client.call_tool("evalve_loop_status", {"loop_id": "loop-1"})
    return [block.text for block in result.content], fake


async def status_text(*script) -> tuple[str, FakeBackend]:
    blocks, fake = await status_blocks(*script)
    return "\n\n".join(blocks), fake


class InstructionTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_passed_opted_in_loop_read_by_its_loop_owner_has_the_instruction_after_the_json(self):
        (body, _lines, instruction), fake = await status_blocks(answer(body=PASSED), answer(body=ACCOUNT))
        self.assertEqual(json.loads(body), PASSED)
        self.assertTrue(instruction.startswith("DRAFT PR INSTRUCTION"))
        for fact in (
            "evalve-loop-loop-1", COMMIT, CONTROL_PROMPT, WINNING_PROMPT, "git worktree", "gh pr create --draft",
            "evalve_loop_record_draft_pr", "Evalve Loop: studybot, loop-1", "**Loop:** Refund policy (loop-1)",
            "agent version id version-id-7", f"built commit {COMMIT}", "cohort version id cohort-1, 2 sessions",
            "s-1, s-2", "**Evaluators:** policy, tone", "Winner is Experiment 2", "Control Experiment 0.5000",
            "Winner 1.0000", "Target: 100% (absolute).", "WRITE a short summary", "Experiment 1: Say the policy name., mean pass^k 0.7500",
            "WRITE a few sentences", "`not_created`", "`failed`", "Do not make a second PR",
        ):
            self.assertIn(fact, instruction)
        self.assertEqual([request.url.path for request in fake.requests], ["/evalve/v1/loops/loop-1", "/evalve/v1/me"])

    async def test_the_pr_body_gives_the_target_derived_from_the_control_experiment(self):
        setup = {key: value for key, value in PASSED["setup"].items() if key != "target"}
        setup |= {"rigor": "medium", "n": 5, "k": 2, "improvement_over_control": "0.5", "effective_target": "0.75"}
        reply, _ = await status_text(answer(body=with_(setup=setup)), answer(body=ACCOUNT))
        instruction = reply.split("DRAFT PR INSTRUCTION", 1)[1]
        self.assertIn("Target: 75% (Control 50% + 50% of the shortfall).", instruction)

    async def test_the_pr_body_gives_the_rigor_with_n_and_k_after_the_target(self):
        for setup, words in (
            ({"rigor": "medium", "n": 5, "k": 2}, "Target: 100% (absolute). Rigor: Medium (n 5, k 2)."),
            ({"n": 5, "k": 3}, "Target: 100% (absolute). Rigor: not recorded (n 5, k 3)."),
        ):
            with self.subTest(setup=setup):
                reply, _ = await status_text(answer(body=with_(setup=PASSED["setup"] | setup)), answer(body=ACCOUNT))
                self.assertIn(words, reply.split("DRAFT PR INSTRUCTION", 1)[1])

    async def test_a_prompt_only_winner_with_the_full_pair_does_not_claim_a_model_change(self):
        reply, _ = await status_text(answer(body=PASSED), answer(body=ACCOUNT))
        for words in ("changed the model", "changes the prompt only", "also changed the model"):
            self.assertNotIn(words, reply)
        self.assertIn("WINNING PROMPT (in full)", reply)

    async def test_a_prompt_winner_keeps_its_draft_pr_instructions_with_compact_history(self):
        experiments = [PASSED["experiments"][0]] + [
            experiment | {"proposed_edit": {}, "proposed_system_prompt_omitted": True}
            for experiment in PASSED["experiments"][1:]
        ]
        reply, _ = await status_text(answer(body=with_(experiments=experiments)), answer(body=ACCOUNT))
        self.assertIn("WINNING PROMPT (in full)", reply)
        self.assertIn(WINNING_PROMPT, reply)

    async def test_a_prompt_and_model_winner_says_the_pr_changes_the_prompt_only_and_names_the_model(self):
        override = {"system_prompt": WINNING_PROMPT, "model": "gpt-4o"}
        experiments = [
            *PASSED["experiments"][:1],
            {"number": 1, "change": "Use gpt-4o.", "mean": "0.7", "base_experiment": 0,
             "override": {"system_prompt": CONTROL_PROMPT, "model": "gpt-4o"}, "proposed_edit": {"model": "gpt-4o"}},
            {"number": 2, "change": "Cite the policy.", "mean": "1.0", "base_experiment": 1,
             "override": override, "proposed_edit": {"system_prompt": WINNING_PROMPT}},
        ]
        winner = PASSED["winner"] | {"override": override}
        reply, _ = await status_text(answer(body=with_(winner=winner, experiments=experiments)), answer(body=ACCOUNT))
        for words in ("changed the prompt and the model (`gpt-4o`)", "changes the prompt only", "body must name the model"):
            self.assertIn(words, reply)

    async def test_a_model_only_winner_with_the_full_pair_says_to_report_not_created(self):
        override = {"system_prompt": CONTROL_PROMPT, "model": "gpt-4o"}
        experiments = [
            PASSED["experiments"][0],
            {"number": 1, "change": "Use gpt-4o.", "mean": "1.0", "base_experiment": 0,
             "override": override, "proposed_edit": {"model": "gpt-4o"}},
        ]
        winner = PASSED["winner"] | {"experiment": 1, "override": override}
        reply, _ = await status_text(answer(body=with_(winner=winner, experiments=experiments)), answer(body=ACCOUNT))
        self.assertIn("The Winner has no prompt change (it changed the model to `gpt-4o`)", reply)
        self.assertIn("Step 5 applies to this Loop: when step 3 finds no existing PR", reply)
        self.assertNotIn("go to step 9", reply)
        self.assertNotIn("WINNING PROMPT", reply)

    async def test_a_winner_from_before_edits_were_recorded_has_a_sparse_override_where_the_key_is_the_change(self):
        experiments = [PASSED["experiments"][0], {"number": 2, "change": "Cite.", "mean": "1.0", "override": {"system_prompt": WINNING_PROMPT}}]
        winner = PASSED["winner"] | {"override": {"system_prompt": WINNING_PROMPT}}
        reply, _ = await status_text(answer(body=with_(winner=winner, experiments=experiments)), answer(body=ACCOUNT))
        self.assertIn("WINNING PROMPT (in full)", reply)
        self.assertNotIn("also changed the model", reply)

    async def test_a_missing_control_prompt_falls_back_to_the_control_experiment_and_then_to_the_code(self):
        setup = PASSED["setup"] | {"control_prompt": None}
        experiments = [PASSED["experiments"][0] | {"override": {"system_prompt": "From Experiment 0."}}, *PASSED["experiments"][1:]]
        reply, _ = await status_text(answer(body=with_(setup=setup, experiments=experiments)), answer(body=ACCOUNT))
        self.assertIn("From Experiment 0.", reply)
        reply, _ = await status_text(answer(body=with_(setup=setup)), answer(body=ACCOUNT))
        self.assertIn("CONTROL PROMPT: not given in the Loop. Find the current system prompt", reply)

    async def test_the_agent_version_id_comes_from_a_control_run_and_is_never_invented(self):
        setup = PASSED["setup"] | {"agent_version": "studybot@7"}
        reply, _ = await status_text(answer(body=with_(setup=setup)), answer(body=ACCOUNT))
        self.assertIn("agent version id version-id-7,", reply)
        experiments = [PASSED["experiments"][0] | {"runs": []}, *PASSED["experiments"][1:]]
        reply, _ = await status_text(answer(body=with_(setup=setup, experiments=experiments)), answer(body=ACCOUNT))
        self.assertIn("agent version id studybot@7,", reply)
        reply, _ = await status_text(answer(body=with_(setup=PASSED["setup"] | {"agent_version": None}, experiments=experiments)), answer(body=ACCOUNT))
        self.assertIn("agent version id not recorded in the Loop status", reply)

    async def test_a_failed_record_gives_the_instruction_again_with_its_reason(self):
        record = {"state": "failed", "reason": "gh is not logged in"}
        reply, _ = await status_text(answer(body=with_(draft_pr=record)), answer(body=ACCOUNT))
        for words in ("DRAFT PR INSTRUCTION", "gh is not logged in", "cannot fix yourself", "Do not try again"):
            self.assertIn(words, reply)

    async def test_the_cases_with_no_instruction_return_the_backend_text_and_ask_nobody_who_the_caller_is(self):
        cases = {
            "draft_pr is false": with_(setup=PASSED["setup"] | {"draft_pr": False}),
            "running": with_(status="running", outcome=None),
            "running at the target": with_(status="running", outcome=None, next={"action": "confirm"}),
            "another outcome": with_(outcome="already_passing"),
            "stopped": with_(status="completed", outcome="stopped_idle", winner=None),
            "record opened": with_(draft_pr={"state": "opened", "branch": "b", "commit": COMMIT, "url": "u"}),
            "record not_created": with_(draft_pr={"state": "not_created", "reason": "r"}),
        }
        for name, status in cases.items():
            with self.subTest(case=name):
                raw = json.dumps(status)
                blocks, fake = await status_blocks(httpx.Response(200, text=raw))
                self.assertEqual(blocks[0], raw)
                self.assertNotIn("DRAFT PR INSTRUCTION", "".join(blocks))
                self.assertEqual(len(fake.requests), 1)

    async def test_a_caller_that_is_not_the_loop_owner_gets_the_status_only(self):
        blocks, _ = await status_blocks(answer(body=PASSED), answer(body={"id": "account-2"}))
        self.assertEqual(json.loads(blocks[0]), PASSED)
        self.assertNotIn("DRAFT PR INSTRUCTION", "".join(blocks))

    async def test_when_the_account_cannot_be_read_the_status_has_no_instruction(self):
        for second in (answer(500, {"detail": "Broken."}), answer(body={"name": "no id"})):
            blocks, _ = await status_blocks(answer(body=PASSED), second)
            self.assertEqual(json.loads(blocks[0]), PASSED)
            self.assertNotIn("DRAFT PR INSTRUCTION", "".join(blocks))

    async def test_the_account_is_read_once_for_the_status_and_the_list(self):
        fake = FakeBackend(answer(body=PASSED), answer(body=ACCOUNT), answer())
        async with session(fake) as client:
            await client.call_tool("evalve_loop_status", {"loop_id": "loop-1"})
            await client.call_tool("evalve_loop_list", {})
        self.assertEqual([request.url.path for request in fake.requests], [
            "/evalve/v1/loops/loop-1", "/evalve/v1/me", "/evalve/v1/loops",
        ])
        self.assertEqual(dict(fake.requests[-1].url.params), {"owner_account_id": "account-1"})


class RecordTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_tool_sends_the_report_and_returns_the_loop_status(self):
        stored = PASSED | {"draft_pr": {"state": "opened"}}
        fake = FakeBackend(answer(body=stored))
        async with session(fake) as client:
            result = await client.call_tool("evalve_loop_record_draft_pr", {
                "loop_id": "loop-1", "state": "opened", "branch": "evalve-loop-loop-1", "commit": COMMIT,
                "url": "https://github.com/o/r/pull/1",
            })
        self.assertFalse(result.isError)
        self.assertEqual(json.loads(text(result)), stored)
        (request,) = fake.requests
        self.assertEqual((request.method, request.url.path), ("PUT", "/evalve/v1/loops/loop-1/draft-pr"))
        self.assertEqual(fake.bodies(), [{
            "state": "opened", "branch": "evalve-loop-loop-1", "commit": COMMIT, "url": "https://github.com/o/r/pull/1",
        }])

    async def test_fields_that_are_not_given_are_not_sent(self):
        fake = FakeBackend(answer())
        async with session(fake) as client:
            await client.call_tool("evalve_loop_record_draft_pr", {"loop_id": "loop-1", "state": "failed", "reason": "No login."})
        self.assertEqual(fake.bodies(), [{"state": "failed", "reason": "No login."}])

    async def test_a_refusal_of_the_backend_is_a_tool_error_with_its_message(self):
        for status in (403, 409, 422):
            with self.subTest(status=status):
                fake = FakeBackend(answer(status, {"detail": "The record is final."}))
                async with session(fake) as client:
                    result = await client.call_tool("evalve_loop_record_draft_pr", {"loop_id": "loop-1", "state": "opened"})
                self.assertTrue(result.isError)
                self.assertIn("The record is final.", text(result))
                self.assertEqual(len(fake.requests), 1)

    async def test_a_state_that_the_contract_does_not_have_makes_no_request(self):
        fake = FakeBackend()
        async with session(fake) as client:
            result = await client.call_tool("evalve_loop_record_draft_pr", {"loop_id": "loop-1", "state": "done"})
        self.assertTrue(result.isError)
        self.assertEqual(fake.requests, [])


if __name__ == "__main__":
    unittest.main()
