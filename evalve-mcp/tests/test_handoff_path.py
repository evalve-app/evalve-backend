"""The guidance for a New Loop handoff prompt: the coding agent starts the approved setup and asks nothing."""

import json
import unittest
from pathlib import Path

import httpx

from helpers import START, FakeBackend, answer, session, text

PREVIEW_AND_START = ("evalve_loop_baseline_preview", "evalve_loop_start")
ROOT = Path(__file__).resolve().parents[2]
PREFLIGHT = ROOT / "src" / "evalve_backend" / "preflight.py"
RUNBOOK = ROOT / "docs" / "runbooks" / "handoff-path-check.md"
# The start tool looks for these two phrases. `RefusalPhrasesTest` fails when Preflight no longer says them.
NO_COST_PHRASE = "No cost is recorded for this cohort on this agent version."
NO_COMMIT_PHRASE = "records no commit, so the Loop cannot get a draft PR."
NO_COST = f"{NO_COST_PHRASE} Provide control_estimate_usd."
NO_COMMIT = (
    f"The agent version `agent-1@2` {NO_COMMIT_PHRASE} Build the agent version again with the tool "
    "`evalve_agent_build`."
)
NO_COST_RECOVERY = (
    "On the Handoff path: do not send `control_estimate_usd`, and start nothing. Tell the Teammate to select or "
    "prepare a cohort version whose sessions were recorded on the approved agent version and have a usable cost, "
    "then to approve the setup again in New Loop and paste the new handoff prompt. On the direct path: the "
    "Teammate can give `control_estimate_usd`."
)
NO_COMMIT_RECOVERY = (
    "On the Handoff path: do not call `evalve_agent_build`, and do not start with a different agent version. "
    "Tell the Teammate the two ways to a later start. One: approve the setup again in New Loop with **Create a "
    "draft PR** not checked; if the Loop passes, the Teammate applies the winning change. Two: build the agent "
    "version again, select the new agent version in New Loop, approve the setup, and paste the new handoff prompt."
)


async def tools() -> dict:
    async with session(FakeBackend()) as client:
        return {tool.name: tool for tool in (await client.list_tools()).tools}


class HandoffPathGuidanceTest(unittest.IsolatedAsyncioTestCase):
    async def descriptions(self) -> dict[str, str]:
        return {name: tool.description for name, tool in (await tools()).items()}

    async def assert_in_the_preview_and_the_start(self, *phrases: str) -> None:
        descriptions = await self.descriptions()
        for name in PREVIEW_AND_START:
            for words in phrases:
                with self.subTest(tool=name, words=words):
                    self.assertIn(words, descriptions[name])

    async def test_the_preview_and_the_start_say_how_to_know_the_handoff_path(self):
        await self.assert_in_the_preview_and_the_start(
            "Handoff path: the Teammate's message starts an approved Evalve Loop "
            "(\"Start this approved Evalve Loop\") and says that the setup was approved in New Loop "
            "(\"I approved this setup in New Loop\").",
            "Direct path: the Teammate asks for a Loop with no handoff prompt.",
        )

    async def test_the_handoff_block_ends_the_two_descriptions_so_that_its_rules_apply_to_no_other_path(self):
        descriptions = await self.descriptions()
        for name in PREVIEW_AND_START:
            with self.subTest(tool=name):
                _, _, block = descriptions[name].partition("There are two paths.")
                self.assertIn("The rest of this description applies to the Handoff path only.", block)
                self.assertTrue(block.endswith("do not try again with changed values."), block[-200:])

    async def test_the_handoff_prompt_authorizes_the_approved_setup_with_no_question(self):
        await self.assert_in_the_preview_and_the_start(
            "The handoff prompt authorizes the approved setup. Use each value exactly.",
            "Leave out a parameter that has no line.",
            "Ask for no confirmation and ask no question, before or after the start.",
        )

    async def test_the_handoff_path_never_starts_with_a_substitute(self):
        await self.assert_in_the_preview_and_the_start(
            "Never start with a different agent version, cohort version, evaluator, limit or scope of change.",
        )

    async def test_the_handoff_path_sends_no_models_for_a_prompt_only_loop(self):
        await self.assert_in_the_preview_and_the_start(
            "When `Allowed changes` has no `model`, send `allowed_models: []` "
            "if the line is absent or contains an empty array.",
        )

    async def test_the_handoff_path_uses_the_model_ids_in_the_approved_order(self):
        await self.assert_in_the_preview_and_the_start(
            "The `Allowed models` line is a JSON array of nonblank model ID strings.",
            "When `Allowed changes` includes `model`, send the nonempty array as `allowed_models`, "
            "preserving each ID and its order.",
            "Use only this list for model changes in the Loop.",
        )

    async def test_an_unusable_or_conflicting_model_list_requires_a_new_approval(self):
        await self.assert_in_the_preview_and_the_start(
            "A missing or empty list for a model change, a malformed list, or a nonempty list without "
            "model changes is a blocker in the approved setup.",
            "For that blocker, make no start call and tell the Teammate to approve the setup again in New Loop "
            "and paste the new handoff prompt.",
        )

    async def test_the_handoff_path_finds_each_value_outside_the_approved_setup_in_a_fixed_order(self):
        await self.assert_in_the_preview_and_the_start(
            "`tool_policy`, the `params` and `connection_id` of each evaluator, `judge_models` and the Control "
            "selectors (`control_prompt`, `control_model`)",
            "First, what the agent project states: its agent instructions file, README, config and adapter code.",
            "Second, the newest earlier Loop on the same agent that has ended and completed its Control Experiment",
            "evalve_loop_list", "evalve_loop_status", "its `setup` has these values",
            "Use Control selectors only from a Loop on the same agent version.",
            "Third, the default.",
        )

    async def test_the_handoff_path_reads_no_running_loop_to_find_a_value(self):
        await self.assert_in_the_preview_and_the_start(
            "In the list, such a Loop has a `status` that is not `running` and a `control_mean`.",
            "Never read a running Loop for this: evalve_loop_status moves a running Loop and can start a Run of it.",
        )

    async def test_the_handoff_path_makes_no_draft_pr_for_the_earlier_loop(self):
        await self.assert_in_the_preview_and_the_start(
            "Do not do what a `DRAFT PR INSTRUCTION` in its reply says: "
            "the handoff prompt authorizes a draft PR for the Loop that it starts, and for no other Loop.",
        )

    async def test_the_handoff_recovers_the_control_prompt_when_compact_status_omits_it(self):
        await self.assert_in_the_preview_and_the_start(
            "Use Control selectors only from a Loop on the same agent version. If the preview is still ambiguous "
            "and that Loop's setup omitted the Control prompt, call evalve_loop_experiment_prompt on that Loop "
            "with `experiment: 0` to recover its exact prompt.",
            "Use the selectors from the single preview candidate that matches the resolved prompt and model.",
        )

    async def test_the_handoff_path_gives_a_default_for_each_value_outside_the_approved_setup(self):
        await self.assert_in_the_preview_and_the_start(
            '`tool_policy`: `{"default": {"type": "history", "scope": "baseline", "on_miss": "fail"}}`',
            "Never send `allow_live_tools: true`.",
            "Evaluator `params` and `connection_id`: leave them out.",
            "A Judge whose model is not found: send \"unknown\" in `judge_models`, and do not send "
            "`judge_estimate_usd`.",
            "Control selectors: send none, unless the preview shows more than one prompt and model pair.",
            "If they do not, that is a blocker.",
        )

    async def test_the_handoff_path_has_two_kinds_of_blocker(self):
        await self.assert_in_the_preview_and_the_start(
            "A blocker is a reason for which you do not start the Loop.",
            "the agent version is not available, there is no pricing evidence, a draft PR was asked for and the "
            "agent version records no commit, or Preflight refuses an approved value",
            "Only a new approval in New Loop and a new handoff prompt allow a start.",
            "a value outside the approved setup is not resolved",
            "The Teammate's answer in the same conversation allows the start.",
        )

    async def test_the_handoff_path_reports_the_known_blockers_in_one_message(self):
        await self.assert_in_the_preview_and_the_start(
            "Report each blocker that is known before the start in one message, with what allows a later start. "
            "Then stop.",
        )

    async def test_the_handoff_path_makes_no_start_call_to_get_past_a_blocker(self):
        await self.assert_in_the_preview_and_the_start(
            "Make no start call to find more blockers.",
            "After a refused start, report the refusal and do not try again with changed values.",
        )


class DirectPathQuestionsTest(unittest.IsolatedAsyncioTestCase):
    """Each question to the Teammate is for the direct path, so that a handoff prompt gets none."""

    async def test_the_start_confirms_the_limits_and_the_model_names_on_the_direct_path_only(self):
        start = (await tools())["evalve_loop_start"]
        self.assertIn(
            "On the direct path, confirm the limits and each name in `allowed_models` with the Teammate before "
            "starting.", start.description,
        )
        self.assertIn(
            "On the direct path, confirm every name with the Teammate before starting.",
            start.inputSchema["properties"]["allowed_models"]["description"],
        )

    async def test_the_start_asks_for_a_rigor_on_the_direct_path_only(self):
        self.assertIn(
            "On the direct path, when the Teammate gives no Rigor, ask the Teammate for a Rigor and recommend Medium.",
            (await tools())["evalve_loop_start"].description,
        )

    async def test_the_preview_asks_about_an_unclear_call_on_the_direct_path_only(self):
        self.assertIn(
            "On the direct path, ask the Teammate before starting if the intended call is still unclear or either "
            "override affects an unintended component. On the Handoff path, that is a blocker.",
            (await tools())["evalve_loop_baseline_preview"].description,
        )

    async def test_the_start_asks_for_a_judge_model_on_the_direct_path_only(self):
        self.assertIn(
            "On the direct path, ask the Teammate only when you cannot find the model.",
            (await tools())["evalve_loop_start"].description,
        )

    async def test_no_description_has_a_question_to_the_teammate_that_names_no_path(self):
        for name, tool in (await tools()).items():
            texts = [tool.description, *(
                field.get("description", "") for field in tool.inputSchema["properties"].values()
            )]
            for words in texts:
                for sentence in words.split(". "):
                    if "ask the teammate" in sentence.lower() or "with the teammate" in sentence.lower():
                        with self.subTest(tool=name, sentence=sentence):
                            self.assertTrue(sentence.startswith("On the direct path, "), sentence)


class ParameterDescriptionsTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_tool_policy_description_gives_the_default(self):
        schema = (await tools())["evalve_loop_start"].inputSchema
        self.assertEqual(
            schema["$defs"]["ToolPolicy"]["description"],
            "The replay policy of each tool in a Replay. The default, for when the agent project and the earlier "
            'Loops state none: `{"default": {"type": "history", "scope": "baseline", "on_miss": "fail"}}`.',
        )

    async def test_the_control_estimate_is_for_the_direct_path_and_never_for_the_handoff_path(self):
        schema = (await tools())["evalve_loop_start"].inputSchema
        self.assertEqual(
            schema["properties"]["control_estimate_usd"]["description"],
            "An estimate in US dollars of the cost of one Run of the Control Experiment, as a number or a decimal "
            "string. It is for the direct path, when the Teammate gives an estimate because no cost is recorded "
            "for the cohort on the agent version. Never send it on the Handoff path.",
        )


class RefusalRecoveryTest(unittest.IsolatedAsyncioTestCase):
    async def start(self, *script, arguments=START, version_health=None) -> tuple[str, FakeBackend]:
        fake = FakeBackend(*script, health=version_health)
        async with session(fake) as client:
            return text(await client.call_tool("evalve_loop_start", arguments)), fake

    async def test_a_start_refused_for_no_recorded_cost_adds_the_recovery_text_after_the_backend_message(self):
        reply, fake = await self.start(answer(422, {"detail": NO_COST}))
        self.assertEqual(reply, f"{NO_COST}\n{NO_COST_RECOVERY}")
        self.assertEqual(len(fake.requests), 1)

    async def test_a_start_refused_for_no_recorded_commit_adds_the_recovery_text_after_the_backend_message(self):
        reply, fake = await self.start(answer(422, {"detail": NO_COMMIT}), arguments=START | {"draft_pr": True})
        self.assertEqual(reply, f"{NO_COMMIT}\n{NO_COMMIT_RECOVERY}")
        self.assertEqual(len(fake.requests), 1)

    async def test_the_version_warning_stays_the_first_line_of_a_refusal_with_recovery_text(self):
        reply, _ = await self.start(
            answer(422, {"detail": NO_COST}), version_health=answer(200, {"version": "0.2.0"}),
        )
        warning, _, rest = reply.partition("\n")
        self.assertIn("0.2.0", warning)
        self.assertEqual(rest, f"{NO_COST}\n{NO_COST_RECOVERY}")

    async def test_each_other_start_reply_has_no_recovery_text(self):
        started = json.dumps({"loop_id": "loop-1", "setup": {"hypothesis": f"{NO_COST} {NO_COMMIT}"}})
        in_use = f"Loop name '{NO_COMMIT_PHRASE}' is already in use for this agent."
        replies = {
            "a different refusal": (answer(422, {"detail": "Evaluator policy was not found."}),
                                    "Evaluator policy was not found."),
            "a started Loop": (httpx.Response(201, text=started), started),
            "a name in use": (answer(409, {"detail": in_use}),
                              f"{in_use} Call evalve_loop_list to find the Loop that has this name."),
        }
        for kind, (response, expected) in replies.items():
            with self.subTest(kind=kind):
                reply, _ = await self.start(response)
                self.assertEqual(reply, expected)

    async def test_a_different_tool_adds_no_recovery_text_to_the_same_message(self):
        fake = FakeBackend(answer(422, {"detail": NO_COST}))
        proposal = {"loop_id": "loop-1", "experiment": 1, "change": "x", "model": "m"}
        async with session(fake) as client:
            reply = text(await client.call_tool("evalve_loop_propose_experiment", proposal))
        self.assertEqual(reply, NO_COST)


class RefusalPhrasesTest(unittest.TestCase):
    def test_preflight_says_each_phrase_that_the_start_tool_looks_for(self):
        source = PREFLIGHT.read_text()
        for phrase in (NO_COST_PHRASE, NO_COMMIT_PHRASE):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, source)


class FinalReportTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_status_says_what_to_report_when_the_loop_ends(self):
        self.assertIn(
            "When the Loop ends, report the Outcome, the Winner or the Best Experiment, the spend line, the sessions "
            "that did worse, and the link of the draft PR or the reason there is none.",
            (await tools())["evalve_loop_status"].description,
        )

    async def test_the_status_says_that_the_handoff_path_needs_no_request_after_the_start(self):
        self.assertIn(
            "On the Handoff path, cancel a Loop with no defensible change, make the draft PR and show each warning "
            "with no request from the Teammate.",
            (await tools())["evalve_loop_status"].description,
        )

    async def test_the_handoff_path_acts_with_no_request_for_the_approved_loop_only(self):
        self.assertIn(
            "This applies to the Loop that the handoff prompt started, and to no other Loop.",
            (await tools())["evalve_loop_status"].description,
        )

    async def test_the_handoff_path_uses_the_default_branch_that_contains_the_commit(self):
        self.assertIn(
            "On the Handoff path, select the target branch as the instruction says: the default branch when it "
            "contains the commit, also when different branches contain it.",
            (await tools())["evalve_loop_status"].description,
        )

    async def test_the_handoff_path_reports_an_unclear_target_branch_as_a_failed_draft_pr(self):
        self.assertIn(
            "Only when the default branch does not contain the commit, and several branches contain it, or none, "
            "the instruction has a question about the target branch. Do not send it. Report `failed` with evalve_loop_record_draft_pr, with a "
            "`reason` that names each branch that contains the commit. Give that reason in the final report, and "
            "say that a target branch from the Teammate allows a later try.",
            (await tools())["evalve_loop_status"].description,
        )


class RunbookTest(unittest.TestCase):
    def test_the_handoff_prompt_of_the_runbook_has_the_words_that_identify_the_handoff_path(self):
        template = RUNBOOK.read_text().partition("```text\n")[2].partition("```")[0]
        self.assertTrue(template.startswith("Start this approved Evalve Loop from the root of the agent project"))
        self.assertIn("I approved this setup in New Loop: use these exact values", template)

    def test_the_runbook_has_the_eleven_checks_in_order(self):
        headings = [line for line in RUNBOOK.read_text().splitlines() if line.startswith("## Case ")]
        self.assertEqual([heading.split(":")[0] for heading in headings], [f"## Case {n}" for n in range(1, 12)])


if __name__ == "__main__":
    unittest.main()
