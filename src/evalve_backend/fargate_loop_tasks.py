"""The Fargate Loop task lifecycle used by driving calls."""

from asyncio import to_thread
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import logging
import re
from secrets import token_urlsafe

from botocore.exceptions import BotoCoreError, ClientError
from psycopg import Error as DatabaseError

from evalve_backend import aws
from evalve_backend.loop_steps import StepUnavailable
from evalve_backend.loop_tasks import hash_secret
from evalve_backend.settings import Settings
from evalve_backend.store import LIVE_TASK_STATES, Store

logger = logging.getLogger(__name__)
CONTAINER = "supervisor"


class LaunchFailed(Exception):
    """The ECS response did not confirm the launch."""


class FargateLoopTaskLifecycle:
    def __init__(self, store: Store, settings: Settings, make_client: aws.ClientFactory):
        assert settings.fargate and settings.aws_region and settings.agent_image_repository
        self._store = store
        self._settings = settings.fargate
        self._region = settings.aws_region
        self._repository = settings.agent_image_repository
        self._make_client = make_client

    async def ensure_alive(self, loop: dict, agent_version: dict | Callable[[], Awaitable[dict]], *,
                           before_submit: bool, open_run: tuple[int, int] | None = None) -> None:
        try:
            attempt = await to_thread(self._store.latest_loop_task, loop["loop_id"])
            if attempt is not None and self._can_reuse(attempt, datetime.now(timezone.utc), before_submit=before_submit):
                return
            if callable(agent_version):
                agent_version = await agent_version()
                # The Supervisor can poll while the request to Kitaru is in flight.
                attempt = await to_thread(self._store.latest_loop_task, loop["loop_id"])
                if attempt is not None and self._can_reuse(
                    attempt, datetime.now(timezone.utc), before_submit=before_submit,
                ):
                    return
            await to_thread(self._launch, loop, agent_version, attempt, open_run)
        except DatabaseError:
            # An ARN write may have failed after ECS accepted the launch. The next drive uses
            # the stored state and Supervisor heartbeat to decide whether it can reuse the task.
            raise StepUnavailable from None

    def _launch(self, loop: dict, agent_version: dict, attempt: dict | None,
                open_run: tuple[int, int] | None) -> None:
        loop_id = loop["loop_id"]

        run_spec = agent_version.get("run_spec") or {}
        env = run_spec.get("env") or {}
        digest = env.get("EVALVE_AGENT_IMAGE_DIGEST") if isinstance(env, dict) else None
        if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise StepUnavailable

        if attempt is not None and attempt["state"] in LIVE_TASK_STATES:
            self._store.end_loop_task(loop_id, attempt["attempt"], "stopped")

        secret = token_urlsafe(32)
        experiment, run = open_run if open_run is not None else (None, None)
        number = self._store.add_loop_task(
            loop["owner_account_id"], loop_id, hash_secret(secret), experiment=experiment, run=run,
        )
        if number is None:
            raise StepUnavailable

        reason = "Could not resolve the ECS task definition."
        try:
            ecs = self._make_client("ecs", self._region, None)
            if attempt is not None and attempt["task_arn"] and attempt["state"] != "stopped":
                self._stop_ecs_task(ecs, attempt["task_arn"])
            definition = self._task_definition(ecs, digest)
            if not self._store.record_loop_task_arns(loop_id, number, task_definition_arn=definition):
                raise LaunchFailed
            reason = "ECS did not confirm the Loop task launch."
            task_arn = self._run_task(ecs, definition, loop_id, number, secret)
            if not self._store.record_loop_task_arns(loop_id, number, task_arn=task_arn):
                raise LaunchFailed
        except (BotoCoreError, ClientError, LaunchFailed):
            self._store.end_loop_task(loop_id, number, "failed_start", reason)
            logger.warning("%s Loop %s, attempt %s.", reason, loop_id, number)
            raise StepUnavailable from None

    async def stop(self, loop_id: str) -> None:
        try:
            await to_thread(self._stop, loop_id)
        except DatabaseError:
            raise StepUnavailable from None

    def _stop(self, loop_id: str) -> None:
        attempt = self._store.latest_loop_task(loop_id)
        if attempt is None:
            return
        self._store.end_loop_task(loop_id, attempt["attempt"], "stopped")
        if task_arn := attempt["task_arn"]:
            try:
                ecs = self._make_client("ecs", self._region, None)
            except (BotoCoreError, ClientError):
                logger.warning("Could not create the ECS client to stop Loop %s.", loop_id)
                return
            self._stop_ecs_task(ecs, task_arn)

    def _stop_ecs_task(self, ecs, task_arn: str) -> None:
        try:
            ecs.stop_task(cluster=self._settings.cluster, task=task_arn)
        except (BotoCoreError, ClientError):
            logger.warning("ECS could not stop the Loop task.")

    def _task_definition(self, ecs, digest: str) -> str:
        settings = self._settings
        family = f"evalve-loop-task-{digest.removeprefix('sha256:')[:32]}"
        container = {
            "name": CONTAINER, "image": f"{self._repository}@{digest}", "essential": True,
            "entryPoint": ["/usr/bin/timeout", "--kill-after=30", str(settings.hard_lifetime_seconds),
                           "/usr/local/bin/python3", "/opt/evalve/supervisor.py"],
            "user": "1000", "linuxParameters": {"initProcessEnabled": True}, "stopTimeout": 120,
            "logConfiguration": {"logDriver": "awslogs", "options": {
                "awslogs-group": settings.log_group, "awslogs-region": self._region,
                "awslogs-stream-prefix": "evalve-loop-task",
            }},
        }
        definition = {
            "family": family, "containerDefinitions": [container], "requiresCompatibilities": ["FARGATE"],
            "networkMode": "awsvpc", "runtimePlatform": {"cpuArchitecture": "X86_64", "operatingSystemFamily": "LINUX"},
            "cpu": str(settings.cpu), "memory": str(settings.memory), "executionRoleArn": settings.execution_role_arn,
        }
        try:
            current = ecs.describe_task_definition(taskDefinition=family)["taskDefinition"]
        except ecs.exceptions.ClientException as error:
            # ECS reports a missing family as a ClientException, also used for other failures.
            if error.response["Error"].get("Message", "").rstrip(".") != "Unable to describe task definition":
                raise
        else:
            containers = current.get("containerDefinitions", [])
            if (not current.get("taskRoleArn") and len(containers) == 1 and not containers[0].get("secrets")
                    and all(containers[0].get(key) == value for key, value in container.items())
                    and all(current.get(key) == value for key, value in definition.items()
                            if key != "containerDefinitions")):
                return current["taskDefinitionArn"]
        return ecs.register_task_definition(**definition)["taskDefinition"]["taskDefinitionArn"]

    def _run_task(self, ecs, definition: str, loop_id: str, attempt: int, secret: str) -> str:
        settings = self._settings
        environment = {
            "EVALVE_BACKEND_URL": settings.public_url, "EVALVE_LOOP_ID": loop_id, "EVALVE_LOOP_TASK_SECRET": secret,
            "KITARU_API_URL": settings.kitaru_public_url, "EVALVE_MAX_REPLAYS": str(settings.max_replays),
            "EVALVE_POLL_INTERVAL_SECONDS": str(settings.poll_interval_seconds),
            "EVALVE_IDLE_TIMEOUT_SECONDS": str(settings.idle_timeout_seconds),
            "EVALVE_SOFT_LIFETIME_SECONDS": str(settings.soft_lifetime_seconds),
        }
        result = ecs.run_task(
            cluster=settings.cluster, taskDefinition=definition, launchType="FARGATE", count=1,
            networkConfiguration={"awsvpcConfiguration": {
                "subnets": [settings.subnet], "securityGroups": [settings.security_group], "assignPublicIp": "ENABLED",
            }},
            clientToken=sha256(f"{loop_id}:{attempt}".encode()).hexdigest(),
            tags=[{"key": "evalve:loop", "value": loop_id}, {"key": "evalve:attempt", "value": str(attempt)}],
            overrides={"containerOverrides": [{"name": CONTAINER, "environment": [
                {"name": name, "value": value} for name, value in environment.items()
            ]}]},
        )
        tasks = result.get("tasks", [])
        if result.get("failures") or len(tasks) != 1 or not tasks[0].get("taskArn"):
            raise LaunchFailed
        return tasks[0]["taskArn"]

    def _can_reuse(self, attempt: dict, now: datetime, *, before_submit: bool) -> bool:
        age = now - attempt["created_at"]
        if before_submit and age > timedelta(seconds=self._settings.soft_lifetime_seconds):
            return False
        if attempt["state"] == "alive":
            last_poll = attempt["last_poll_at"]
            return last_poll is not None and now - last_poll < timedelta(seconds=self._settings.liveness_window_seconds)
        return (
            attempt["state"] == "starting"
            and bool(attempt["task_arn"])
            and age < timedelta(seconds=self._settings.start_grace_seconds)
        )
