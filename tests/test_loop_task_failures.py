"""Loop failure handling through the v1 routes, with ECS stubbed and fake Kitaru."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from pathlib import Path
import os
import select
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory

import boto3
from botocore.stub import Stubber

import test_steps
from fake_kitaru import AGENT_VERSION_ID


class LoopTaskFailuresTest(test_steps.StepsTest):
    EXECUTOR = "fargate"

    def setUp(self):
        super().setUp()
        self.digest = "sha256:" + "d" * 64
        self.family = "evalve-loop-task-" + "d" * 32
        self.definition = f"arn:aws:ecs:us-east-1:123456789012:task-definition/{self.family}:1"
        self.kitaru.agent_versions[AGENT_VERSION_ID]["run_spec"]["env"] |= {
            "EVALVE_AGENT_IMAGE_DIGEST": self.digest, "EVALVE_SUPERVISOR_CONTRACT_VERSION": "1",
        }
        self.ecs = boto3.client("ecs", region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")
        self.launch = self.enterContext(patch.object(self.ecs, "run_task", wraps=self.ecs.run_task))
        self.register = self.enterContext(patch.object(self.ecs, "register_task_definition", wraps=self.ecs.register_task_definition))
        self.stub = self.enterContext(Stubber(self.ecs))
        test_steps.FargateLaunchTest.configure_fargate(self, self.ecs)
        self.addCleanup(self.assert_ended_loops_refuse_all_task_secrets)

    def assert_ended_loops_refuse_all_task_secrets(self):
        for loop_id, loop in self.store._loops.items():
            if loop["status"] != "running":
                for task in self.store.list_loop_tasks(loop_id):
                    self.assertFalse(self.store.accepts_loop_task(loop_id, task["secret_hash"]),
                                     f"Ended Loop {loop_id} retained task {task['attempt']} authentication.")

    def queue_launch(self, *, failure=None, task="original"):
        self.stub.add_client_error("describe_task_definition", "ClientException", "Unable to describe task definition.")
        self.stub.add_response("register_task_definition", {"taskDefinition": {"taskDefinitionArn": self.definition}})
        reply = {"failures": [{"reason": failure}]} if failure else {"tasks": [{"taskArn": self.task_arn(task)}]}
        self.stub.add_response("run_task", reply)

    @staticmethod
    def task_arn(name):
        return f"arn:aws:ecs:us-east-1:123456789012:task/evalve/{name}"

    def test_three_failed_launches_end_the_loop_and_show_the_reason(self):
        self.queue_launch(failure="capacity unavailable")
        self.assertEqual(self.start().status_code, 503)
        (loop_id,) = self.store._loops
        self.queue_launch(failure="capacity unavailable")
        detail = self.status(loop_id)
        self.assertEqual(detail["loop_task"]["state"], "start_failed")
        self.assertEqual(detail["loop_task"]["failed_starts"], 2)
        self.assertEqual(detail["loop_task"]["message"],
                         "The Loop task did not start (start 2 of 3 failed): "
                         "ECS refused the Loop task launch: capacity unavailable. Call the status again in a minute.")
        self.queue_launch(failure="capacity unavailable")
        detail = self.status(loop_id)
        self.assertEqual((detail["status"], detail["outcome"]), ("failed", "error"))
        self.assertEqual(detail["reason"], "The Loop task did not start 3 times. Last reason: "
                         "ECS refused the Loop task launch: capacity unavailable")
        self.assertEqual(self.kitaru.requests_to("POST", test_steps.RUNS), [])
        self.assertFalse(self.store.accepts_loop_task(loop_id, self.store.latest_loop_task(loop_id)["secret_hash"]))
        self.stub.assert_no_pending_responses()

    def test_three_failed_launches_in_experiment_2_end_the_loop_and_not_only_the_experiment(self):
        self.queue_launch()
        loop_id = self.started(n=1, k=1, target="0.9")
        self.ready(loop_id)
        for number in (1, 2):
            self.finish("fail")
            step = self.status(loop_id)["next"]
            self.assertEqual((step["action"], step["experiment"]), ("needs_change", number))
            if number == 1:
                self.assertEqual(self.propose(loop_id).status_code, 201)
        runs = len(self.kitaru.requests_to("POST", test_steps.RUNS))
        # The Loop task dies while the Loop waits for the change of Experiment 2.
        self.store._tasks[loop_id][0]["last_poll_at"] -= timedelta(minutes=1)
        self.stub.add_response("describe_tasks", {"tasks": [{
            "taskArn": self.task_arn("original"), "lastStatus": "STOPPED", "stoppedReason": "task died",
        }]})
        self.stub.add_response("stop_task", {})
        self.queue_launch(failure="capacity unavailable")
        self.propose(loop_id, test_steps.CHANGE | {"experiment": 2, "system_prompt": "Cite the date."})
        for _ in range(2):
            self.queue_launch(failure="capacity unavailable")
            detail = self.status(loop_id)
        self.assertEqual((detail["status"], detail["outcome"]), ("failed", "error"))
        self.assertTrue(detail["reason"].startswith("The Loop task did not start 3 times."), detail["reason"])
        self.assertEqual([experiment["state"] for experiment in detail["experiments"]], ["complete", "complete", "running"])
        self.assertEqual(len(self.kitaru.requests_to("POST", test_steps.RUNS)), runs)
        self.stub.assert_no_pending_responses()

    def test_a_non_throttling_registration_refusal_ends_the_loop_immediately(self):
        self.stub.add_client_error("describe_task_definition", "ClientException", "Unable to describe task definition.")
        self.stub.add_client_error("register_task_definition", "AccessDeniedException", http_status_code=400)
        reply = self.start()
        self.assertEqual(reply.status_code, 422)
        (loop_id,) = self.store._loops
        loop = self.stored(loop_id)
        self.assertEqual((loop["status"], loop["outcome"]), ("failed", "error"))
        self.assertIn("AccessDeniedException", loop["reason"])
        self.assertEqual(len(self.store.list_loop_tasks(loop_id)), 1)
        self.stub.assert_no_pending_responses()

    def test_a_task_stopped_inside_start_grace_is_detected_without_treating_exit_two_as_missing(self):
        self.queue_launch()
        loop_id = self.started()
        self.stub.add_response("describe_tasks", {"tasks": [{
            "taskArn": self.task_arn("original"), "lastStatus": "STOPPED", "stopCode": "EssentialContainerExited",
            "stoppedReason": "Essential container in task exited", "containers": [{"name": "supervisor", "exitCode": 2}],
        }]}, {"cluster": "evalve", "tasks": [self.task_arn("original")]})
        self.stub.add_response("stop_task", {})
        self.queue_launch(failure="capacity unavailable")
        with self.assertLogs("evalve_backend.fargate_loop_tasks", level="WARNING") as logs:
            detail = self.status(loop_id)
        self.assertEqual(detail["status"], "running")
        self.assertEqual(detail["loop_task"]["failed_starts"], 2)
        self.assertIn("EssentialContainerExited", " ".join(logs.output))
        self.assertIn("Essential container in task exited", self.store.list_loop_tasks(loop_id)[0]["stop_reason"])
        self.stub.assert_no_pending_responses()

    def test_the_dedicated_missing_supervisor_signal_ends_the_loop_on_first_attempt(self):
        self.queue_launch()
        loop_id = self.started()
        self.stub.add_response("describe_tasks", {"tasks": [{
            "taskArn": self.task_arn("original"), "lastStatus": "STOPPED", "stopCode": "EssentialContainerExited",
            "stoppedReason": "Essential container in task exited", "containers": [{"name": "supervisor", "exitCode": 78}],
        }]})
        self.stub.add_response("stop_task", {})
        detail = self.status(loop_id)
        self.assertEqual((detail["status"], detail["outcome"]), ("failed", "error"))
        self.assertIn("Supervisor", detail["reason"])
        self.assertEqual(len(self.store.list_loop_tasks(loop_id)), 1)
        self.stub.assert_no_pending_responses()

    def test_two_failed_replacements_exhaust_the_run_then_the_next_failed_start_ends_the_loop(self):
        self.queue_launch()
        loop_id = self.started()
        secret = self.task_secret()
        reply = self.api.post(f"{test_steps.LOOPS}/{loop_id}/task/poll",
                              headers={"Authorization": "EvalveLoopTask " + secret}, json={"contract_version": 1})
        self.assertEqual(reply.status_code, 200)
        for job in self.kitaru.jobs:
            task = self.kitaru.add_task(job, "agent", "pending")
            task["attempt"] = 0
        self.store._tasks[loop_id][0]["last_poll_at"] -= timedelta(minutes=1)
        self.stub.add_response("describe_tasks", {"tasks": [{
            "taskArn": self.task_arn("original"), "lastStatus": "STOPPED", "stoppedReason": "task died",
        }]})
        self.stub.add_response("stop_task", {})
        self.queue_launch(failure="capacity unavailable")
        self.assertEqual(self.status(loop_id)["loop_task"]["failed_starts"], 1)
        self.queue_launch(failure="capacity unavailable")
        detail = self.status(loop_id)
        run = detail["experiments"][0]["runs"][0]
        self.assertEqual(run["result"]["outcome"], "incomplete")
        self.assertIn("Three Loop tasks", run["result"]["run_error"])
        self.assertEqual(run["result"]["claimed_agent_tasks"], 0)
        self.assertEqual(detail["spend"]["accounted_usd"], "0")
        self.assertEqual(detail["loop_task"]["failed_starts"], 2)
        self.assertEqual(len(self.store.list_loop_tasks(loop_id)), 3)
        self.queue_launch(failure="capacity unavailable")
        detail = self.status(loop_id)
        self.assertEqual((detail["status"], detail["outcome"]), ("failed", "error"))
        self.assertEqual(len(self.store.list_loop_tasks(loop_id)), 4)
        self.stub.assert_no_pending_responses()

    def task_secret(self):
        environment = self.launch.call_args.kwargs["overrides"]["containerOverrides"][0]["environment"]
        return next(v["value"] for v in environment if v["name"] == "EVALVE_LOOP_TASK_SECRET")

    def ready(self, loop_id):
        secret = self.task_secret()
        reply = self.api.post(f"{test_steps.LOOPS}/{loop_id}/task/poll",
                              headers={"Authorization": "EvalveLoopTask " + secret}, json={"contract_version": 1})
        self.assertEqual(reply.status_code, 200)
        return secret

    def test_temporary_describe_failure_changes_no_counter_and_does_not_extend_the_run_deadline(self):
        self.queue_launch()
        loop_id = self.started(max_experiments=1, n=1, k=1)
        before = self.store.list_loop_tasks(loop_id)
        self.stub.add_client_error("describe_tasks", "ServerException", http_status_code=503)
        self.assertEqual(self.status(loop_id)["status"], "running")
        self.assertEqual(self.store.list_loop_tasks(loop_id), before)
        expired = datetime.now(timezone.utc) - timedelta(seconds=1)
        self.store._loops[loop_id]["experiments"][0]["runs"][0]["deadline_at"] = expired
        detail = self.status(loop_id, test_steps.SESSION)
        self.assertEqual((detail["status"], detail["next"]["action"]), ("running", "retry"))
        self.assertEqual(detail["experiments"][0]["runs"][0]["result"]["outcome"], "incomplete")
        self.assertEqual(self.stored(loop_id)["experiments"][0]["runs"][0]["deadline_at"], expired)
        self.stub.assert_no_pending_responses()

    def test_describe_permission_refusal_is_terminal(self):
        self.queue_launch()
        loop_id = self.started()
        self.stub.add_client_error("describe_tasks", "AccessDeniedException", http_status_code=403)
        self.stub.add_response("stop_task", {})
        detail = self.status(loop_id)
        self.assertEqual((detail["status"], detail["outcome"]), ("failed", "error"))
        self.assertIn("DescribeTasks", detail["reason"])
        self.assertIn("AccessDeniedException", detail["reason"])
        self.assertFalse(self.store.accepts_loop_task(loop_id, self.store.latest_loop_task(loop_id)["secret_hash"]))
        self.stub.assert_no_pending_responses()

    def test_a_recent_poll_avoids_describe_and_a_reused_task_is_pinned_for_the_next_run(self):
        self.queue_launch()
        loop_id = self.started()
        self.ready(loop_id)
        with patch.object(self.ecs, "describe_tasks", wraps=self.ecs.describe_tasks) as describe:
            self.assertEqual(self.status(loop_id)["loop_task"]["state"], "alive")
            self.finish("pass")
            detail = self.status(loop_id)
            self.assertEqual(len(detail["experiments"][0]["runs"]), 2)
            describe.assert_not_called()
        for number in (1, 2):
            self.assertEqual(self.store.get_run(None, loop_id, 0, number)["loop_task_start_attempt"], 1)
        self.assertEqual(self.launch.call_count, 1)
        self.stub.assert_no_pending_responses()

    def test_dashboard_reads_a_failed_start_without_mutating_counters_or_calling_aws(self):
        self.queue_launch(failure="capacity unavailable")
        self.assertEqual(self.start().status_code, 503)
        (loop_id,) = self.store._loops
        before = self.store.list_loop_tasks(loop_id)
        with patch.object(self.ecs, "_make_api_call", wraps=self.ecs._make_api_call) as aws_calls:
            detail = self.status(loop_id, test_steps.SESSION)
            self.assertEqual(detail["loop_task"], {
                "state": "start_failed", "failed_starts": 1, "failed_start_limit": 3,
                "message": "The Loop task did not start (start 1 of 3 failed): "
                           "ECS refused the Loop task launch: capacity unavailable. Call the status again in a minute.",
            })
            self.assertEqual(detail["status"], "running")
            self.assertEqual(self.kitaru.requests_to("POST", test_steps.RUNS), [])
            aws_calls.assert_not_called()
        self.assertEqual(self.store.list_loop_tasks(loop_id), before)
        self.assertEqual(self.launch.call_count, 1)

    def test_the_first_successful_poll_resets_the_failed_start_sequence(self):
        self.queue_launch(failure="capacity")
        self.assertEqual(self.start().status_code, 503)
        (loop_id,) = self.store._loops
        self.queue_launch(failure="capacity")
        self.assertEqual(self.status(loop_id)["loop_task"]["failed_starts"], 2)
        self.queue_launch()
        self.assertEqual(self.status(loop_id)["loop_task"]["failed_starts"], 2)
        self.ready(loop_id)
        self.assertEqual(self.status(loop_id)["loop_task"]["failed_starts"], 0)
        self.stub.assert_no_pending_responses()

    def test_requeued_agent_tasks_still_charge_the_estimate_after_the_worker_id_is_erased(self):
        self.queue_launch()
        loop_id = self.started()
        self.finish("incomplete", cost="0.01")
        tasks = [t for t in self.kitaru.tasks.values() if t["kind"] == "agent"]
        tasks[0].update(worker_id=None, status="pending", attempt=1)
        tasks[1]["attempt"] = 0
        detail = self.status(loop_id, test_steps.SESSION)
        result = detail["experiments"][0]["runs"][0]["result"]
        self.assertEqual(result["claimed_agent_tasks"], 1)
        self.assertEqual(detail["spend"]["accounted_usd"], "0.10")
        self.assertEqual(self.status(loop_id, test_steps.SESSION)["spend"], detail["spend"])

    def test_unknown_claim_history_is_saved_and_charged_conservatively(self):
        self.queue_launch()
        loop_id = self.started()
        self.finish("incomplete", cost="0.01")
        for task in self.kitaru.tasks.values():
            task.pop("attempt", None)
        detail = self.status(loop_id, test_steps.SESSION)
        self.assertIsNone(detail["experiments"][0]["runs"][0]["result"]["claimed_agent_tasks"])
        self.assertEqual(detail["spend"]["accounted_usd"], "0.10")
        self.assertEqual(self.status(loop_id, test_steps.SESSION)["spend"], detail["spend"])

    def test_a_failed_cancel_keeps_the_secret_until_the_terminal_failure_is_settled(self):
        self.queue_launch()
        loop_id = self.started()
        secret = self.ready(loop_id)
        self.store._tasks[loop_id][0]["last_poll_at"] -= timedelta(minutes=1)
        self.stub.add_client_error("describe_tasks", "AccessDeniedException", http_status_code=403)
        self.kitaru.fail("POST", r"/api/v1/experiment-runs/[^/]+/cancel", 503)
        reply = self.api.get(f"{test_steps.LOOPS}/{loop_id}", headers=test_steps.OWNER)
        self.assertEqual(reply.status_code, 503)
        self.assertTrue(self.store.accepts_loop_task(loop_id, test_steps.hash_secret(secret)))
        self.assertEqual(self.stored(loop_id)["status"], "running")
        self.stub.add_response("stop_task", {})
        detail = self.status(loop_id)
        self.assertEqual((detail["status"], detail["outcome"]), ("failed", "error"))
        self.assertEqual(len(detail["experiments"][0]["runs"]), 1)
        self.assertFalse(self.store.accepts_loop_task(loop_id, test_steps.hash_secret(secret)))
        self.stub.assert_no_pending_responses()

    def test_launch_api_errors_distinguish_configuration_throttling_and_service_failures(self):
        cases = [
            ("run_task", "AccessDeniedException", 403, True),
            ("run_task", "ThrottlingException", 400, False),
            ("run_task", "RequestLimitExceeded", 400, False),
            ("run_task", "ServerException", 500, False),
            ("register_task_definition", "ServerException", 500, False),
            ("register_task_definition", "ThrottlingException", 400, False),
            ("describe_task_definition", "AccessDeniedException", 400, True),
        ]
        for index, (operation, code, status, terminal) in enumerate(cases):
            with self.subTest(operation=operation, code=code):
                name = f"AWS refusal {index}"
                if operation != "describe_task_definition":
                    self.stub.add_client_error("describe_task_definition", "ClientException", "Unable to describe task definition.")
                if operation == "run_task":
                    self.stub.add_response("register_task_definition", {"taskDefinition": {"taskDefinitionArn": self.definition}})
                self.stub.add_client_error(operation, code, http_status_code=status)
                reply = self.start({"name": name}, key=name)
                self.assertEqual(reply.status_code, 422 if terminal else 503, reply.text)
                loop_id = next(reversed(self.store._loops))
                self.assertEqual(self.stored(loop_id)["status"], "failed" if terminal else "running")
                self.assertIsNone(self.stored(loop_id)["experiments"][0]["runs"][0]["run_id"])
                task = self.store.latest_loop_task(loop_id)
                self.assertIn(code, task["stop_reason"])
                self.assertEqual(task["state"], "failed_start")
                self.assertEqual(task["terminal_failure"], terminal)
                self.stub.assert_no_pending_responses()

    def test_start_grace_expiration_counts_even_when_ecs_still_reports_running(self):
        self.queue_launch()
        loop_id = self.started()
        self.store._tasks[loop_id][0]["created_at"] -= timedelta(seconds=301)
        self.stub.add_response("describe_tasks", {"tasks": [{"taskArn": self.task_arn("original"), "lastStatus": "RUNNING"}]})
        self.stub.add_response("stop_task", {})
        self.queue_launch(failure="capacity unavailable")
        detail = self.status(loop_id)
        self.assertEqual(detail["loop_task"]["failed_starts"], 2)
        self.assertIn("start grace", self.store.list_loop_tasks(loop_id)[0]["stop_reason"])
        self.stub.assert_no_pending_responses()

    def test_the_reserved_exit_code_on_an_old_definition_is_an_ordinary_failure(self):
        self.queue_launch()
        loop_id = self.started()
        self.store._tasks[loop_id][0]["supervisor_precheck"] = False
        self.stub.add_response("describe_tasks", {"tasks": [{
            "taskArn": self.task_arn("original"), "lastStatus": "STOPPED",
            "containers": [{"name": "supervisor", "exitCode": 78}],
        }]})
        self.stub.add_response("stop_task", {})
        self.queue_launch(failure="capacity unavailable")
        self.assertEqual(self.status(loop_id)["status"], "running")
        self.stub.assert_no_pending_responses()

    def test_the_registered_launch_check_distinguishes_missing_files_from_supervisor_exit_two(self):
        self.queue_launch()
        self.started()
        entry = self.register.call_args.kwargs["containerDefinitions"][0]["entryPoint"]
        self.assertEqual(entry[:2], ["/usr/bin/timeout", "--kill-after=30"])
        with TemporaryDirectory(prefix="evalve-sc271-launch-") as directory:
            script = Path(directory) / "supervisor.py"
            command = [sys.executable, *entry[entry.index("-c"):-1], str(script)]
            missing = subprocess.run(command, capture_output=True, text=True, timeout=5)
            self.assertEqual(missing.returncode, 78, missing.stderr)
            script.write_text("raise SystemExit(2)\n")
            ordinary = subprocess.run(command, capture_output=True, text=True, timeout=5)
            self.assertEqual(ordinary.returncode, 2, ordinary.stderr)
            script.write_text("raise SystemExit(78)\n")
            reserved = subprocess.run(command, capture_output=True, text=True, timeout=5)
            self.assertEqual(reserved.returncode, 1, reserved.stderr)
            script.write_text("raise SystemExit(0)\n")
            success = subprocess.run(command, capture_output=True, text=True, timeout=5)
            self.assertEqual(success.returncode, 0, success.stderr)

    def test_a_refused_poll_contract_ends_the_loop_on_the_next_drive(self):
        self.queue_launch()
        loop_id = self.started()
        secret = self.task_secret()
        reply = self.api.post(f"{test_steps.LOOPS}/{loop_id}/task/poll", json={"contract_version": 2},
                              headers={"Authorization": "EvalveLoopTask " + secret})
        self.assertEqual(reply.status_code, 409)
        self.stub.add_response("stop_task", {})
        detail = self.status(loop_id)
        self.assertEqual(detail["status"], "failed")
        self.assertIn("contract version 2", detail["reason"])
        self.assertIn("1 to 1", detail["reason"])
        self.assertEqual(self.launch.call_count, 1)
        self.stub.assert_no_pending_responses()

    def test_a_claim_history_outage_does_not_make_collection_fail_or_discount_the_run(self):
        self.queue_launch()
        loop_id = self.started()
        self.finish("incomplete", cost="0.01")
        self.kitaru.fail("GET", "/api/v1/tasks", 503)
        detail = self.status(loop_id, test_steps.SESSION)
        self.assertIsNone(detail["experiments"][0]["runs"][0]["result"]["claimed_agent_tasks"])
        self.assertEqual(detail["spend"]["accounted_usd"], "0.10")
        before = len(self.kitaru.requests_to("GET", "/api/v1/tasks"))
        self.status(loop_id, test_steps.SESSION)
        self.assertEqual(len(self.kitaru.requests_to("GET", "/api/v1/tasks")), before)

    def test_three_previously_ready_tasks_exhaust_one_run_without_a_fourth_launch(self):
        self.queue_launch()
        loop_id = self.started()
        self.ready(loop_id)
        for job in self.kitaru.jobs:
            self.kitaru.add_task(job, "agent", "pending")
        for index, name in enumerate(("original", "replacement-2", "replacement-3"), start=1):
            current = self.store._tasks[loop_id][-1]
            current["last_poll_at"] -= timedelta(minutes=1)
            self.stub.add_response("describe_tasks", {"tasks": [{"taskArn": self.task_arn(name), "lastStatus": "STOPPED"}]})
            self.stub.add_response("stop_task", {})
            if index < 3:
                self.queue_launch(task=f"replacement-{index + 1}")
            detail = self.status(loop_id)
            if index < 3:
                self.ready(loop_id)
        result = detail["experiments"][0]["runs"][0]["result"]
        self.assertEqual(result["outcome"], "incomplete")
        self.assertEqual(result["run_error"], "Three Loop tasks stopped during this Run. Last reason: The ECS task stopped.")
        self.assertEqual(len(self.kitaru.requests_to("POST", r"/api/v1/experiment-runs/[^/]+/cancel")), 1)
        self.assertTrue(all(run["status"] == "canceled" for run in self.kitaru.runs.values()))
        self.assertEqual(detail["loop_task"]["failed_starts"], 0)
        self.assertEqual(self.launch.call_count, 3)
        self.stub.assert_no_pending_responses()

    def test_a_refused_contract_keeps_the_secret_but_gives_no_assignments_until_cancel_settles(self):
        self.queue_launch()
        loop_id = self.started()
        secret = self.ready(loop_id)
        headers = {"Authorization": "EvalveLoopTask " + secret}
        reply = self.api.post(f"{test_steps.LOOPS}/{loop_id}/task/poll", headers=headers, json={"contract_version": 2})
        self.assertEqual(reply.status_code, 409)
        self.kitaru.fail("POST", r"/api/v1/experiment-runs/[^/]+/cancel", 503)
        self.assertEqual(self.api.get(f"{test_steps.LOOPS}/{loop_id}", headers=test_steps.OWNER).status_code, 503)
        self.assertTrue(self.store.accepts_loop_task(loop_id, test_steps.hash_secret(secret)))
        before = self.store.latest_loop_task(loop_id)
        reply = self.api.post(f"{test_steps.LOOPS}/{loop_id}/task/poll", headers=headers, json={"contract_version": 1})
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(reply.json()["assignments"], [])
        self.assertEqual(self.store.latest_loop_task(loop_id), before)
        self.stub.add_response("stop_task", {})
        self.assertEqual(self.status(loop_id)["status"], "failed")
        self.assertFalse(self.store.accepts_loop_task(loop_id, test_steps.hash_secret(secret)))
        self.stub.assert_no_pending_responses()

    def test_a_terminal_failure_adopts_and_cancels_a_run_whose_submit_reply_was_lost(self):
        self.queue_launch()
        self.kitaru.lose_next_reply("POST", test_steps.RUNS)
        self.assertEqual(self.start().status_code, 503)
        (loop_id,) = self.store._loops
        secret = self.task_secret()
        reply = self.api.post(f"{test_steps.LOOPS}/{loop_id}/task/poll",
                              headers={"Authorization": "EvalveLoopTask " + secret}, json={"contract_version": 2})
        self.assertEqual(reply.status_code, 409)
        self.stub.add_response("stop_task", {})
        detail = self.status(loop_id)
        self.assertEqual(detail["status"], "failed")
        run = detail["experiments"][0]["runs"][0]
        self.assertIsNotNone(run["run_id"])
        self.assertEqual(run["result"]["outcome"], "incomplete")
        self.assertEqual(len(self.kitaru.requests_to("POST", r"/api/v1/experiment-runs/[^/]+/cancel")), 1)
        self.assertTrue(all(run["status"] == "canceled" for run in self.kitaru.runs.values()))
        self.stub.assert_no_pending_responses()

    def test_the_third_stale_task_keeps_its_secret_until_run_limit_cancellation_settles(self):
        self.queue_launch()
        loop_id = self.started()
        self.ready(loop_id)
        for index, name in enumerate(("original", "replacement-2"), start=1):
            self.store._tasks[loop_id][-1]["last_poll_at"] -= timedelta(minutes=1)
            self.stub.add_response("describe_tasks", {"tasks": [{"taskArn": self.task_arn(name), "lastStatus": "STOPPED"}]})
            self.stub.add_response("stop_task", {})
            self.queue_launch(task=f"replacement-{index + 1}")
            self.status(loop_id)
            self.ready(loop_id)
        secret = self.task_secret()
        self.store._tasks[loop_id][-1]["last_poll_at"] -= timedelta(minutes=1)
        self.stub.add_response("describe_tasks", {"tasks": [{"taskArn": self.task_arn("replacement-3"), "lastStatus": "RUNNING"}]})
        self.kitaru.fail("POST", r"/api/v1/experiment-runs/[^/]+/cancel", 503)
        self.assertEqual(self.api.get(f"{test_steps.LOOPS}/{loop_id}", headers=test_steps.OWNER).status_code, 503)
        self.assertTrue(self.store.accepts_loop_task(loop_id, test_steps.hash_secret(secret)))
        self.assertEqual(self.status(loop_id, test_steps.SESSION)["status"], "running")
        self.stub.add_response("stop_task", {})
        detail = self.status(loop_id)
        self.assertEqual(detail["experiments"][0]["runs"][0]["result"]["outcome"], "incomplete")
        self.assertFalse(self.store.accepts_loop_task(loop_id, test_steps.hash_secret(secret)))
        self.assertEqual(self.launch.call_count, 3)
        self.stub.assert_no_pending_responses()

    def test_a_terminal_failure_waits_for_an_unconfirmed_submit_to_settle(self):
        self.queue_launch()
        self.kitaru.fail("POST", test_steps.RUNS, 503)
        self.assertEqual(self.start().status_code, 503)
        (loop_id,) = self.store._loops
        secret = self.task_secret()
        self.api.post(f"{test_steps.LOOPS}/{loop_id}/task/poll",
                      headers={"Authorization": "EvalveLoopTask " + secret}, json={"contract_version": 2})
        self.assertEqual(self.api.get(f"{test_steps.LOOPS}/{loop_id}", headers=test_steps.OWNER).status_code, 503)
        self.assertEqual(self.stored(loop_id)["status"], "running")
        self.assertTrue(self.store.accepts_loop_task(loop_id, test_steps.hash_secret(secret)))
        self.assertEqual(len(self.kitaru.requests_to("POST", test_steps.RUNS)), 1)
        self.store._loops[loop_id]["experiments"][0]["runs"][0]["start_sent_at"] -= timedelta(minutes=3)
        self.stub.add_response("stop_task", {})
        self.assertEqual(self.status(loop_id)["status"], "failed")
        self.assertFalse(self.store.accepts_loop_task(loop_id, test_steps.hash_secret(secret)))
        self.assertEqual(len(self.kitaru.requests_to("POST", test_steps.RUNS)), 1)
        self.stub.assert_no_pending_responses()

    def test_a_lost_submit_reply_cannot_bypass_the_three_task_run_limit(self):
        self.queue_launch()
        self.kitaru.lose_next_reply("POST", test_steps.RUNS)
        self.assertEqual(self.start().status_code, 503)
        (loop_id,) = self.store._loops
        self.ready(loop_id)
        for index, name in enumerate(("original", "replacement-2", "replacement-3"), start=1):
            self.store._tasks[loop_id][-1]["last_poll_at"] -= timedelta(minutes=1)
            self.stub.add_response("describe_tasks", {"tasks": [{"taskArn": self.task_arn(name), "lastStatus": "STOPPED"}]})
            self.stub.add_response("stop_task", {})
            if index < 3:
                self.queue_launch(task=f"replacement-{index + 1}")
                self.kitaru.fail("POST", test_steps.RUNS, 503)
                self.assertEqual(self.api.get(f"{test_steps.LOOPS}/{loop_id}", headers=test_steps.OWNER).status_code, 503)
                self.ready(loop_id)
            else:
                detail = self.status(loop_id)
        result = detail["experiments"][0]["runs"][0]["result"]
        self.assertEqual(result["outcome"], "incomplete")
        self.assertIn("Three Loop tasks", result["run_error"])
        self.assertEqual(self.launch.call_count, 3)
        self.assertEqual(len(self.kitaru.requests_to("POST", test_steps.RUNS)), 3)
        self.assertTrue(all(run["status"] == "canceled" for run in self.kitaru.runs.values()))
        self.stub.assert_no_pending_responses()

    def test_an_exhausted_task_allowance_ends_a_settled_submission_that_created_no_kitaru_run(self):
        self.queue_launch()
        self.kitaru.fail("POST", test_steps.RUNS, 503)
        self.assertEqual(self.start().status_code, 503)
        (loop_id,) = self.store._loops
        self.ready(loop_id)
        for index, name in enumerate(("original", "replacement-2", "replacement-3"), start=1):
            self.store._tasks[loop_id][-1]["last_poll_at"] -= timedelta(minutes=1)
            self.stub.add_response("describe_tasks", {"tasks": [{"taskArn": self.task_arn(name), "lastStatus": "STOPPED"}]})
            if index < 3:
                self.stub.add_response("stop_task", {})
                self.queue_launch(task=f"replacement-{index + 1}")
                self.kitaru.fail("POST", test_steps.RUNS, 503)
                self.assertEqual(self.api.get(f"{test_steps.LOOPS}/{loop_id}", headers=test_steps.OWNER).status_code, 503)
                self.ready(loop_id)
            else:
                self.assertEqual(self.api.get(f"{test_steps.LOOPS}/{loop_id}", headers=test_steps.OWNER).status_code, 503)
        self.assertEqual(self.stored(loop_id)["status"], "running")
        self.store._loops[loop_id]["experiments"][0]["runs"][0]["start_sent_at"] -= timedelta(minutes=3)
        self.stub.add_response("stop_task", {})
        detail = self.status(loop_id)
        self.assertEqual((detail["status"], detail["outcome"]), ("failed", "error"))
        self.assertIn("Three Loop tasks", detail["reason"])
        self.assertEqual(self.kitaru.runs, {})
        self.assertEqual(self.launch.call_count, 3)
        self.assertFalse(self.store.accepts_loop_task(loop_id, self.store.latest_loop_task(loop_id)["secret_hash"]))
        self.stub.assert_no_pending_responses()

    def test_the_launch_check_waits_for_supervisor_drain_after_direct_or_group_shutdown_signals(self):
        self.queue_launch()
        self.started()
        entry = self.register.call_args.kwargs["containerDefinitions"][0]["entryPoint"]
        with TemporaryDirectory(prefix="evalve-sc271-drain-") as directory:
            script = Path(directory) / "supervisor.py"
            script.write_text("""import os, signal, time
signals = []
def stop(signum, frame):
    signals.append(signum)
signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)
print(os.getpid(), flush=True)
while not signals:
    time.sleep(0.01)
time.sleep(0.2)
print(f"drained after {len(signals)} signal", flush=True)
""")
            command = [sys.executable, *entry[entry.index("-c"):-1], str(script)]
            for shutdown in (signal.SIGTERM, signal.SIGINT):
                for group in (False, True):
                    with self.subTest(signal=shutdown, group=group):
                        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                                   text=True, start_new_session=True)
                        child_pid = None
                        try:
                            readable, _, _ = select.select([process.stdout], [], [], 5)
                            self.assertTrue(readable, "The Supervisor did not become ready.")
                            child_pid = int(process.stdout.readline())
                            if group:
                                os.killpg(process.pid, shutdown)
                            else:
                                process.send_signal(shutdown)
                            output, errors = process.communicate(timeout=3)
                            self.assertEqual(process.returncode, 0, errors)
                            self.assertEqual(output, "drained after 1 signal\n")
                        finally:
                            # A failed assertion must not leave an isolated Supervisor behind.
                            for process_group in (process.pid, child_pid):
                                if process_group is not None:
                                    try:
                                        os.killpg(process_group, signal.SIGKILL)
                                    except ProcessLookupError:
                                        pass
                            process.communicate(timeout=3)

    def test_unknown_ecs_stop_fields_are_one_failed_start_and_one_log_preserves_all_raw_values(self):
        self.queue_launch()
        loop_id = self.started()
        self.stub.add_response("describe_tasks", {"tasks": [{
            "taskArn": self.task_arn("original"), "lastStatus": "STOPPED", "stopCode": "UnrecognizedStopCode",
            "stoppedReason": "unrecognized capacity or retirement detail",
            "containers": [{"name": "supervisor", "reason": "unrecognized container detail", "exitCode": 19}],
        }]})
        self.stub.add_response("stop_task", {})
        self.queue_launch(task="replacement")
        with self.assertLogs("evalve_backend.fargate_loop_tasks", level="WARNING") as logs:
            detail = self.status(loop_id)
        self.assertEqual(detail["status"], "running")
        self.assertEqual(detail["loop_task"]["failed_starts"], 1)
        task = self.store.list_loop_tasks(loop_id)[0]
        self.assertEqual(task["state"], "failed_start")
        self.assertEqual(task["stop_reason"], "UnrecognizedStopCode; unrecognized capacity or retirement detail; "
                         "unrecognized container detail")
        self.assertEqual(len(logs.output), 1)
        for value in ("UnrecognizedStopCode", "unrecognized capacity or retirement detail", "unrecognized container detail"):
            self.assertIn(value, logs.output[0])
        self.stub.assert_no_pending_responses()

    def test_a_running_task_inside_start_grace_is_described_once_and_stays_starting(self):
        self.queue_launch()
        loop_id = self.started()
        before = self.store.list_loop_tasks(loop_id)
        self.stub.add_response("describe_tasks", {"tasks": [{
            "taskArn": self.task_arn("original"), "lastStatus": "RUNNING",
        }]}, {"cluster": "evalve", "tasks": [self.task_arn("original")]})
        with patch.object(self.ecs, "describe_tasks", wraps=self.ecs.describe_tasks) as describe:
            detail = self.status(loop_id)
            self.assertEqual(describe.call_count, 1)
        self.assertEqual(detail["loop_task"], {
            "state": "starting", "failed_starts": 0, "failed_start_limit": 3, "message": "The Loop task starts.",
        })
        self.assertEqual(self.store.list_loop_tasks(loop_id), before)
        self.assertEqual(self.launch.call_count, 1)
        self.stub.assert_no_pending_responses()

    def test_an_unclaimed_incomplete_run_uses_zero_budget_and_leaves_the_control_ready_to_retry(self):
        self.queue_launch()
        loop_id = self.started(max_experiments=1, n=1, k=1)
        self.ready(loop_id)
        self.finish("incomplete", cost="0.25")
        for task in self.kitaru.tasks.values():
            if task["kind"] == "agent":
                task["attempt"] = 0
        detail = self.status(loop_id, test_steps.SESSION)
        self.assertEqual((detail["status"], detail["outcome"], detail["next"]["action"]), ("running", None, "retry"))
        self.assertEqual(detail["spend"]["accounted_usd"], "0")
        self.assertEqual(detail["spend"]["recorded_usd"], "0.25")
        self.assertEqual(detail["experiments"][0]["runs"][0]["result"]["claimed_agent_tasks"], 0)
        self.assertEqual(len(self.kitaru.requests_to("POST", test_steps.RUNS)), 1)
        self.stub.assert_no_pending_responses()

    def test_two_unclaimed_incomplete_runs_use_zero_budget_but_end_the_loop(self):
        self.queue_launch()
        loop_id = self.started()
        self.ready(loop_id)
        for number in (1, 2):
            self.finish("incomplete", cost="0.01")
            for task in self.kitaru.tasks.values():
                if task["kind"] == "agent":
                    task["attempt"] = 0
            if number == 2:
                self.stub.add_response("stop_task", {})
            detail = self.status(loop_id, test_steps.SESSION)
            if number == 1:
                self.assertEqual(detail["status"], "running")
                self.status(loop_id)
        self.assertEqual((detail["status"], detail["outcome"]), ("failed", "error"))
        self.assertEqual(detail["reason"], "Two Runs in a row could not be scored.")
        self.assertEqual(detail["spend"]["accounted_usd"], "0")
        self.assertEqual(len(self.kitaru.requests_to("POST", test_steps.RUNS)), 2)
        for run in detail["experiments"][0]["runs"]:
            self.assertEqual(run["result"]["claimed_agent_tasks"], 0)
        self.stub.assert_no_pending_responses()

    def test_one_claimed_agent_task_charges_recorded_cost_when_it_exceeds_the_estimate(self):
        self.queue_launch()
        loop_id = self.started()
        self.finish("incomplete", cost="0.25")
        tasks = [task for task in self.kitaru.tasks.values() if task["kind"] == "agent"]
        for task in tasks:
            task["attempt"] = 0
        tasks[0]["attempt"] = 1
        detail = self.status(loop_id, test_steps.SESSION)
        self.assertEqual(detail["experiments"][0]["runs"][0]["result"]["claimed_agent_tasks"], 1)
        self.assertEqual(detail["spend"]["accounted_usd"], "0.25")
        self.assertEqual(detail["spend"]["recorded_usd"], "0.25")
