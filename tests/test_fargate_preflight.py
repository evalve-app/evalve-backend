"""The preflight of a Loop with the executor `fargate`: the agent image, the contract version of the
Supervisor and the connections of the evaluators (sc-488).

The tests use the v1 routes, the real Loop steps, the fake Kitaru and the memory store. ECR and ECS
are clients with the botocore Stubber.
"""

import json
import unittest
from unittest.mock import patch
from uuid import uuid4

import boto3
from botocore.exceptions import ReadTimeoutError
from botocore.stub import Stubber

from fake_kitaru import AGENT_ID, AGENT_NAME, AGENT_VERSION_ID, EVALUATOR_ID
from helpers import client
from test_steps import FARGATE, RUNS, StepsTest

DIGEST = "sha256:" + "d" * 64
# The request of the preflight to ECR: the repository of EVALVE_AGENT_IMAGE_REPOSITORY and the digest.
IMAGE = {"registryId": "123456789012", "repositoryName": "agents", "imageIds": [{"imageDigest": DIGEST}]}
DEFINITION_ARN = "arn:aws:ecs:us-east-1:123456789012:task-definition/evalve-loop-task-" + "d" * 32 + ":1"
TASK_ARN = "arn:aws:ecs:us-east-1:123456789012:task/evalve/loop-task"
# An evaluator that calls a model, so it needs a key.
NEEDS_KEY = {"provider": "openai", "connection_schema": {"type": "object", "properties": {"OPENAI_API_KEY": {}}}}
NEEDS_CONNECTION = ("The evaluator `policy` needs a connection for the provider `openai`. "
                    "Add a default connection for it, or give a `connection_id`.")
CONNECTIONS = "/api/v1/connections"
# As in Kitaru, the ID of a connection is a UUID.
CONNECTION_ID = "5d6c1f1e-2b7a-4c8e-9f3d-0a1b2c3d4e51"
OTHER_CONNECTION_ID = "5d6c1f1e-2b7a-4c8e-9f3d-0a1b2c3d4e52"
MISSING_CONNECTION_ID = "5d6c1f1e-2b7a-4c8e-9f3d-0a1b2c3d4e40"


def connection(connection_id: str, provider: str, *, default: bool) -> dict:
    return {"id": connection_id, "name": f"{provider} key", "provider": provider, "env": {},
            "secret_keys": ["API_KEY"], "default": default}


def aws_client(service: str):
    return boto3.client(service, region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")


class FargatePreflightTest(StepsTest):
    def setUp(self):
        super().setUp()
        self.env = self.kitaru.agent_versions[AGENT_VERSION_ID]["run_spec"]["env"]
        self.env |= {"EVALVE_AGENT_IMAGE_DIGEST": DIGEST, "EVALVE_SUPERVISOR_CONTRACT_VERSION": "1"}
        self.clients = {"ecr": aws_client("ecr"), "ecs": aws_client("ecs")}
        self.ecr = self.enterContext(Stubber(self.clients["ecr"]))
        self.ecs = self.enterContext(Stubber(self.clients["ecs"]))
        # The services of each AWS client that the backend made.
        self.aws_calls: list[str] = []

        def make_aws_client(service, region, credentials):
            self.aws_calls.append(service)
            return self.clients[service]

        self.api = self.enterContext(client(self.kitaru, store=self.store, app_settings=FARGATE,
                                            make_aws_client=make_aws_client))

    def refused(self, detail: str, *, asks_ecr: bool = False, **settings) -> None:
        reply = self.start(settings, key=str(uuid4()))
        self.assertEqual((reply.status_code, reply.json()), (422, {"detail": detail}))
        self.assertEqual(self.store.list_loops(None), [])
        self.assertEqual(self.aws_calls, ["ecr"] if asks_ecr else [])
        self.ecr.assert_no_pending_responses()

    def starts(self, **settings) -> None:
        """ECR holds the agent image and ECS starts the Loop task, so the Loop starts its first Run."""
        self.ecr.add_response("describe_images", {"imageDetails": [{"imageDigest": DIGEST}]}, IMAGE)
        self.ecs.add_client_error("describe_task_definition", "ClientException", "Unable to describe task definition.")
        self.ecs.add_response("register_task_definition", {"taskDefinition": {"taskDefinitionArn": DEFINITION_ARN}})
        self.ecs.add_response("run_task", {"tasks": [{"taskArn": TASK_ARN}]})
        reply = self.start(settings)
        self.assertEqual(reply.status_code, 201, reply.text)
        self.assertEqual(len(self.kitaru.requests_to("POST", RUNS)), 1)
        self.ecr.assert_no_pending_responses()
        self.ecs.assert_no_pending_responses()

    def test_a_setup_that_passes_each_check_starts_a_loop(self):
        self.kitaru.evaluators[EVALUATOR_ID] |= NEEDS_KEY
        self.kitaru.connections[CONNECTION_ID] = connection(CONNECTION_ID, "openai", default=False)
        self.starts(evaluators=[{"ref": "policy@1", "connection_id": CONNECTION_ID}])
        self.assertEqual(self.aws_calls, ["ecr", "ecs"])

    def test_an_evaluator_with_no_connection_schema_needs_no_connection(self):
        self.starts()
        self.assertEqual(self.kitaru.requests_to("GET", CONNECTIONS + ".*"), [])

    def test_an_evaluator_with_a_default_connection_for_its_provider_passes(self):
        self.kitaru.evaluators[EVALUATOR_ID] |= NEEDS_KEY
        self.kitaru.connections[CONNECTION_ID] = connection(CONNECTION_ID, "openai", default=True)
        self.starts()

    def test_an_agent_image_that_is_not_in_the_repository_is_refused(self):
        self.ecr.add_client_error("describe_images", "ImageNotFoundException", expected_params=IMAGE)
        self.refused(f"The agent image `{DIGEST}` of the agent version `{AGENT_ID}@2` is not in the repository. "
                     "Build the agent image again.", asks_ecr=True)

    def test_another_aws_error_answers_503_and_makes_no_loop(self):
        for code in ("RepositoryNotFoundException", "AccessDeniedException", "ServerException"):
            with self.subTest(code=code):
                self.ecr.add_client_error("describe_images", code)
                reply = self.start(key=code)
                self.assertEqual((reply.status_code, reply.json()),
                                 (503, {"detail": "Kitaru could not finish the Loop request. Try again."}))
                self.assertEqual(self.store.list_loops(None), [])
        self.ecr.assert_no_pending_responses()
        self.assertEqual(self.kitaru.requests_to("POST", RUNS), [])

    def test_aws_that_does_not_answer_answers_503_and_makes_no_loop(self):
        with patch.object(self.clients["ecr"], "describe_images", side_effect=ReadTimeoutError(endpoint_url="ecr")):
            self.assertEqual(self.start().status_code, 503)
        self.assertEqual(self.store.list_loops(None), [])

    def test_an_agent_version_with_no_agent_image_or_a_malformed_digest_is_refused(self):
        for value in (None, "", "d" * 64, "sha256:" + "D" * 64, "sha256:" + "d" * 63):
            with self.subTest(value=value):
                self.env["EVALVE_AGENT_IMAGE_DIGEST"] = value
                if value is None:
                    del self.env["EVALVE_AGENT_IMAGE_DIGEST"]
                self.refused(f"The agent version `{AGENT_ID}@2` has no agent image. "
                             "Build an agent image for it with `evalve build`.")

    def test_an_agent_image_with_no_contract_version_or_one_that_is_not_an_integer_is_refused(self):
        detail = (f"The agent image of the agent version `{AGENT_ID}@2` has no contract version of the Supervisor. "
                  "Build the agent image again.")
        for value in (None, "", "1.0", "one", "1" * 5000):
            with self.subTest(value=None if value is None else value[:12]):
                self.env["EVALVE_SUPERVISOR_CONTRACT_VERSION"] = value
                if value is None:
                    del self.env["EVALVE_SUPERVISOR_CONTRACT_VERSION"]
                self.refused(detail)

    def test_an_evaluator_that_needs_a_key_and_has_no_default_connection_is_refused(self):
        self.kitaru.evaluators[EVALUATOR_ID] |= NEEDS_KEY
        self.kitaru.connections[CONNECTION_ID] = connection(CONNECTION_ID, "anthropic", default=True)
        self.kitaru.connections[OTHER_CONNECTION_ID] = connection(OTHER_CONNECTION_ID, "openai", default=False)
        self.refused(NEEDS_CONNECTION)
        filters = [json.loads(request.url.params["filter"]) for request in self.kitaru.requests_to("GET", CONNECTIONS)]
        self.assertEqual(filters, [{"and": [{"field": "provider", "op": "eq", "value": "openai"},
                                            {"field": "default", "op": "eq", "value": True}]}])

    def test_a_connection_id_that_does_not_exist_is_refused(self):
        self.kitaru.evaluators[EVALUATOR_ID] |= NEEDS_KEY
        self.kitaru.connections[CONNECTION_ID] = connection(CONNECTION_ID, "openai", default=True)
        self.refused(NEEDS_CONNECTION, evaluators=[{"ref": "policy@1", "connection_id": MISSING_CONNECTION_ID}])
        self.assertEqual(len(self.kitaru.requests_to("GET", f"{CONNECTIONS}/{MISSING_CONNECTION_ID}")), 1)

    def test_a_connection_id_that_is_not_a_kitaru_id_is_refused_without_asking_kitaru(self):
        self.kitaru.evaluators[EVALUATOR_ID] |= NEEDS_KEY
        self.kitaru.connections[CONNECTION_ID] = connection(CONNECTION_ID, "openai", default=True)
        for connection_id in ("openai key", "../agents/agent-1"):
            with self.subTest(connection_id=connection_id):
                self.refused(NEEDS_CONNECTION, evaluators=[{"ref": "policy@1", "connection_id": connection_id}])
        self.assertEqual(self.kitaru.requests_to("GET", CONNECTIONS + ".*"), [])

    def test_a_connection_id_in_another_form_of_its_uuid_runs_with_the_id_that_kitaru_writes(self):
        self.kitaru.evaluators[EVALUATOR_ID] |= NEEDS_KEY
        self.kitaru.connections[CONNECTION_ID] = connection(CONNECTION_ID, "openai", default=False)
        self.starts(evaluators=[{"ref": "policy@1", "connection_id": "{" + CONNECTION_ID.upper() + "}"}])
        self.assertEqual(len(self.kitaru.requests_to("GET", f"{CONNECTIONS}/{CONNECTION_ID}")), 1)
        sent = [spec["connection_id"] for experiment in self.kitaru.experiments.values()
                for spec in experiment["evaluators"]]
        self.assertEqual(sent, [CONNECTION_ID])

    def test_the_refusals_name_the_agent_version_as_the_setup_names_it(self):
        del self.env["EVALVE_AGENT_IMAGE_DIGEST"]
        for agent_version in (f"{AGENT_NAME}@2", f"{AGENT_ID}@2"):
            with self.subTest(agent_version=agent_version):
                self.refused(f"The agent version `{agent_version}` has no agent image. "
                             "Build an agent image for it with `evalve build`.", agent_version=agent_version)

    def test_a_contract_version_below_or_above_the_supported_range_is_refused(self):
        for version in ("0", "2"):
            with self.subTest(version=version):
                self.env["EVALVE_SUPERVISOR_CONTRACT_VERSION"] = version
                self.refused(f"The agent image of the agent version `{AGENT_ID}@2` uses contract version {version} "
                             "of the Supervisor. The backend supports versions 1 to 1. Build the agent image again.")


class KitaruExecutorTest(StepsTest):
    def test_with_the_kitaru_executor_a_loop_with_no_agent_image_and_no_connection_starts_with_no_aws_call(self):
        aws_calls = []
        self.api = self.enterContext(client(self.kitaru, store=self.store,
                                            make_aws_client=lambda *arguments: aws_calls.append(arguments)))
        self.kitaru.evaluators[EVALUATOR_ID] |= NEEDS_KEY
        self.assertNotIn("EVALVE_AGENT_IMAGE_DIGEST", self.kitaru.agent_versions[AGENT_VERSION_ID]["run_spec"]["env"])
        self.started()
        self.assertEqual(aws_calls, [])
        self.assertEqual(self.kitaru.requests_to("GET", CONNECTIONS + ".*"), [])


if __name__ == "__main__":
    unittest.main()
