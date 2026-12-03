import unittest

from evalve_backend.control_baseline import ControlBaselineError, resolve_control_baseline


def chat(prompt, model):
    return {
        "node_type": "llm_call", "inputs": {"instructions": prompt}, "system_prompt_selector": "/instructions",
        "requested_model": model, "model": "served-model",
    }


class ControlBaselineTest(unittest.TestCase):
    def test_deduplicates_trimmed_pairs_and_ignores_calls_without_a_prompt(self):
        embedding = {"node_type": "llm_call", "inputs": {"text": "query"}, "requested_model": "embedding"}
        nodes = [embedding, chat("  Prompt A \n", "gpt-4o"), chat("Prompt A", "gpt-4o")]
        self.assertEqual(resolve_control_baseline(nodes), ("Prompt A", "gpt-4o"))

    def test_follows_nested_input_selectors(self):
        node = chat("unused", "gpt-4o") | {
            "inputs": {"messages": [{"system/prompt": "Prompt A"}]},
            "system_prompt_selector": "/messages/0/system~1prompt",
        }
        self.assertEqual(resolve_control_baseline([node]), ("Prompt A", "gpt-4o"))

    def test_prompt_selector_resolves_two_calls_using_the_same_model(self):
        nodes = [chat("Prompt A", "gpt-4o"), chat("Prompt B", "gpt-4o")]
        with self.assertRaisesRegex(ControlBaselineError, "ambiguous.*Prompt A.*Prompt B"):
            resolve_control_baseline(nodes)
        self.assertEqual(resolve_control_baseline(nodes, control_prompt=" Prompt A "), ("Prompt A", "gpt-4o"))

    def test_model_selector_resolves_two_calls_using_the_same_prompt(self):
        nodes = [chat("Prompt A", "gpt-4o"), chat("Prompt A", "gpt-4o-mini")]
        self.assertEqual(resolve_control_baseline(nodes, control_model="gpt-4o-mini"), ("Prompt A", "gpt-4o-mini"))

    def test_selectors_must_match_the_same_call(self):
        nodes = [chat("Prompt A", "gpt-4o"), chat("Prompt B", "gpt-4o-mini")]
        with self.assertRaisesRegex(ControlBaselineError, "No recorded Control pair matches.*Prompt A.*Prompt B"):
            resolve_control_baseline(nodes, control_prompt="Prompt A", control_model="gpt-4o-mini")

    def test_validates_the_selected_model_even_if_only_one_pair_was_recorded(self):
        with self.assertRaisesRegex(ControlBaselineError, "No recorded Control pair matches"):
            resolve_control_baseline([chat("Prompt A", "gpt-4o")], control_model="served-model")

    def test_missing_recorded_prompt_is_an_error_even_if_a_selector_was_supplied(self):
        with self.assertRaisesRegex(ControlBaselineError, "No Control Replay recorded a nonblank system prompt"):
            resolve_control_baseline([chat(" \n", "gpt-4o")], control_prompt="Prompt A")

    def test_missing_requested_model_is_an_error_even_if_the_served_model_is_present(self):
        with self.assertRaisesRegex(ControlBaselineError, "No Control Replay recorded a requested model"):
            resolve_control_baseline([chat("Prompt A", None)])
