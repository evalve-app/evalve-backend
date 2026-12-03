"""sc-578: which live workers outside a Loop can take its tasks, and the warning that names them.

Kitaru 0.27.6 combines the claims of a worker with OR, a job scope keeps only the tasks of that job,
and an `agent` claim with no agent version takes the agent tasks of each version. Selectors are not read.
"""

import unittest

from evalve_backend import loop_rules

LOOP_VERSION = "agent-version-of-the-loop"


def worker(name="laptop", claims=None, job_id=None, platform="bare", live=True) -> dict:
    claims = [{"kind": "agent"}, {"kind": "evaluator"}] if claims is None else claims
    return {
        "id": f"{name}-id", "name": name, "owner_id": "account-1", "live": live,
        "scope": {"claims": claims, "selectors": None, "job_id": job_id},
        "runtime": {"platform": platform},
    }


def warned(*workers) -> list[str]:
    return [w["name"] for w in loop_rules.foreign_workers(list(workers), LOOP_VERSION)]


class ForeignWorkersTest(unittest.TestCase):
    def test_a_worker_with_an_evaluator_claim_is_warned_about(self):
        self.assertEqual(warned(worker(claims=[{"kind": "evaluator"}])), ["laptop"])

    def test_a_worker_with_an_agent_claim_for_every_version_is_warned_about(self):
        self.assertEqual(warned(worker(claims=[{"kind": "agent", "agent_version_id": None}])), ["laptop"])

    def test_a_worker_with_an_agent_claim_for_the_version_of_the_loop_is_warned_about(self):
        self.assertEqual(warned(worker(claims=[{"kind": "agent", "agent_version_id": LOOP_VERSION}])), ["laptop"])

    def test_a_worker_with_no_claim_is_warned_about(self):
        # Kitaru refuses a scope with no claim, and a worker with no claim takes each kind of task.
        self.assertEqual(warned(worker(claims=[])), ["laptop"])

    def test_a_worker_started_without_claim_flags_is_warned_about(self):
        every_kind = [{"kind": k} for k in ("agent", "evaluator", "importer", "analyzer")]
        self.assertEqual(warned(worker(claims=every_kind)), ["laptop"])

    def test_an_importer_and_analyzer_worker_is_not_warned_about(self):
        self.assertEqual(warned(worker(claims=[{"kind": "importer"}, {"kind": "analyzer"}])), [])

    def test_an_agent_worker_for_a_different_version_is_not_warned_about(self):
        self.assertEqual(warned(worker(claims=[{"kind": "agent", "agent_version_id": "other-version"}])), [])

    def test_a_different_version_with_an_evaluator_claim_is_warned_about(self):
        claims = [{"kind": "agent", "agent_version_id": "other-version"}, {"kind": "evaluator"}]
        self.assertEqual(warned(worker(claims=claims)), ["laptop"])

    def test_a_worker_with_a_job_scope_is_not_warned_about(self):
        # The workers of this Loop task and of a different Loop have a job scope.
        self.assertEqual(warned(worker(job_id="job-of-this-loop"), worker(job_id="job-of-another-loop")), [])

    def test_a_worker_that_is_not_live_is_not_warned_about(self):
        self.assertEqual(warned(worker(live=False)), [])

    def test_a_worker_of_a_different_account_is_warned_about(self):
        foreign = worker(name="alyssa-foreign") | {"owner_id": "account-2"}
        self.assertEqual(warned(worker(), foreign), ["laptop", "alyssa-foreign"])

    def test_selectors_are_not_read(self):
        selected = worker()
        selected["scope"]["selectors"] = [{"key": "team", "values": ["other"], "required": True}]
        self.assertEqual(warned(selected), ["laptop"])


class WorkerWarningsTest(unittest.TestCase):
    def test_the_warning_names_the_worker_its_claims_and_platform_and_says_what_to_do(self):
        every_kind = [{"kind": k} for k in ("agent", "evaluator", "importer", "analyzer")]
        warnings = loop_rules.worker_warnings([worker("alyssa-foreign", claims=every_kind)], LOOP_VERSION)
        self.assertEqual(warnings, [
            "A worker that does not belong to this Loop is live and can take its tasks: `alyssa-foreign` "
            "(claims: agent, evaluator, importer, analyzer; platform: bare). A Run that it takes part in is "
            "incomplete. Stop it, or start it with `--claim importer --claim analyzer`.",
        ])

    def test_each_worker_gets_its_own_warning(self):
        warnings = loop_rules.worker_warnings([worker("a"), worker("b", platform="docker")], LOOP_VERSION)
        self.assertEqual(len(warnings), 2)
        self.assertIn("`a` (claims: agent, evaluator; platform: bare)", warnings[0])
        self.assertIn("`b` (claims: agent, evaluator; platform: docker)", warnings[1])

    def test_a_pinned_agent_claim_shows_its_version(self):
        (warning,) = loop_rules.worker_warnings(
            [worker(claims=[{"kind": "agent", "agent_version_id": LOOP_VERSION}])], LOOP_VERSION,
        )
        self.assertIn(f"(claims: agent for agent version {LOOP_VERSION}; platform: bare)", warning)

    def test_a_worker_with_no_claim_says_so(self):
        (warning,) = loop_rules.worker_warnings([worker(claims=[])], LOOP_VERSION)
        self.assertIn("(claims: none; platform: bare)", warning)

    def test_no_worker_that_qualifies_gives_an_empty_list(self):
        self.assertEqual(loop_rules.worker_warnings([], LOOP_VERSION), [])
        self.assertEqual(loop_rules.worker_warnings([worker(job_id="job-1")], LOOP_VERSION), [])

    def test_a_worker_with_no_name_is_named_by_its_id(self):
        nameless = worker() | {"name": ""}
        (warning,) = loop_rules.worker_warnings([nameless], LOOP_VERSION)
        self.assertIn("`laptop-id`", warning)


if __name__ == "__main__":
    unittest.main()
