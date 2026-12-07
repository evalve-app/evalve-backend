"""The Fargate Loop task lifecycle used by driving calls."""

from asyncio import to_thread
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import logging
from secrets import token_urlsafe

from botocore.exceptions import BotoCoreError, ClientError
from psycopg import Error as DatabaseError

from evalve_backend import aws
from evalve_backend.loop_steps import StepUnavailable
from evalve_backend.loop_tasks import agent_image, hash_secret
from evalve_backend.settings import Settings
from evalve_backend.store import LIVE_TASK_STATES, Store
from evalve_backend.task_failures import RUN_TASK_LIMIT, LoopTaskUnavailable, terminal_failure_reason
from evalve_backend.task_sizing import read_task_size

logger = logging.getLogger(__name__)
CONTAINER = "supervisor"
SUPERVISOR_PATH = "/opt/evalve/supervisor.py"
MISSING_SUPERVISOR_EXIT = 78
# Runs outside the image's Supervisor, so absence has a signal distinct from Python's generic exit 2.
SUPERVISOR_LAUNCH_CHECK = f"""import os, signal, subprocess, sys
path = sys.argv[1]
try:
    os.stat(path)
except FileNotFoundError:
    sys.exit({MISSING_SUPERVISOR_EXIT})
requested = set()
forwarded = set()
def request_stop(signum, frame):
    requested.add(signum)
signal.signal(signal.SIGTERM, request_stop)
signal.signal(signal.SIGINT, request_stop)
# A separate session prevents the timeout's group signal from also reaching the child.
child = subprocess.Popen([sys.executable, path], start_new_session=True)
while True:
    for signum in requested - forwarded:
        forwarded.add(signum)
        try:
            child.send_signal(signum)
        except ProcessLookupError:
            pass
    try:
        code = child.wait(timeout=0.1)
        break
    except subprocess.TimeoutExpired:
        pass
sys.exit(1 if code == {MISSING_SUPERVISOR_EXIT} else 128 - code if code < 0 else code)
"""
THROTTLING_CODES = {"Throttling", "ThrottlingException", "RequestLimitExceeded", "TooManyRequestsException",
                    "ThrottledException", "RequestThrottledException", "SlowDown"}


def terminal_aws_error(error: ClientError) -> bool:
    code = error.response.get("Error", {}).get("Code")
    status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
    return 400 <= status < 500 and status != 429 and code not in THROTTLING_CODES


def aws_error_reason(error: ClientError) -> str:
    # Never include request parameters or the exception repr: RunTask carries the channel secret.
    return f"AWS {error.operation_name} failed ({error.response.get('Error', {}).get('Code', 'unknown')})."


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
                           before_submit: bool, open_run: tuple[int, int] | None = None) -> int:
        try:
            attempt = await to_thread(self._inspect, loop["loop_id"])
            await to_thread(self._check_failures, loop)
            if attempt is not None and self._can_reuse(attempt, datetime.now(timezone.utc), before_submit=before_submit):
                return attempt["attempt"]
            if callable(agent_version):
                agent_version = await agent_version()
                # The Supervisor can poll while the request to Kitaru is in flight.
                attempt = await to_thread(self._store.latest_loop_task, loop["loop_id"])
                if attempt is not None and self._can_reuse(
                    attempt, datetime.now(timezone.utc), before_submit=before_submit,
                ):
                    return attempt["attempt"]
            return await to_thread(self._launch, loop, agent_version, attempt, open_run)
        except DatabaseError:
            # An ARN write may have failed after ECS accepted the launch. The next drive uses
            # the stored state and Supervisor heartbeat to decide whether it can reuse the task.
            raise StepUnavailable from None

    def _inspect(self, loop_id: str) -> dict | None:
        attempt = self._store.latest_loop_task(loop_id)
        if attempt is None or attempt["state"] not in LIVE_TASK_STATES:
            return attempt
        now = datetime.now(timezone.utc)
        if (attempt["last_poll_at"] is not None
                and now - attempt["last_poll_at"] < timedelta(seconds=self._settings.liveness_window_seconds)):
            return attempt
        reason = None
        details = None
        terminal = False
        if attempt["task_arn"]:
            try:
                ecs = self._make_client("ecs", self._region, None)
                response = ecs.describe_tasks(cluster=self._settings.cluster, tasks=[attempt["task_arn"]])
            except (BotoCoreError, ClientError) as error:
                if not isinstance(error, ClientError) or not terminal_aws_error(error):
                    raise LoopTaskUnavailable("AWS could not describe the Loop task. Try again.") from None
                reason, terminal = aws_error_reason(error), True
            else:
                task = next((t for t in response.get("tasks", []) if t.get("taskArn") == attempt["task_arn"]), None)
                if task is not None and task.get("lastStatus") == "STOPPED":
                    containers = [{k: c.get(k) for k in ("name", "reason", "exitCode")}
                                  for c in task.get("containers", []) if c.get("name") == CONTAINER]
                    details = {"stopCode": task.get("stopCode"), "stoppedReason": task.get("stoppedReason"),
                               "containers": containers}
                    reason = "; ".join(str(v) for v in [details["stopCode"], details["stoppedReason"],
                                                       *(c["reason"] for c in containers)] if v) or "The ECS task stopped."
                    if (attempt["first_poll_at"] is None and attempt.get("supervisor_precheck")
                            and any(c["exitCode"] == MISSING_SUPERVISOR_EXIT for c in containers)):
                        reason = f"The agent image has no Supervisor at {SUPERVISOR_PATH}. {reason}"
                        terminal = True
                    logger.warning("Loop %s attempt %s stopped: stopCode=%r stoppedReason=%r containers=%r.",
                                   loop_id, attempt["attempt"], details["stopCode"], details["stoppedReason"], containers)
        if reason is None:
            if attempt["state"] == "starting":
                if now - attempt["created_at"] < timedelta(seconds=self._settings.start_grace_seconds):
                    return attempt
                reason = "The Loop task did not poll within its start grace."
            else:
                reason = "The Loop task stopped polling inside its liveness window."
        state = "failed_start" if attempt["first_poll_at"] is None else "stopped"
        self._store.observe_loop_task(loop_id, attempt["attempt"], attempt["last_poll_at"], state, reason,
                                      terminal_failure=terminal, details=details)
        return self._store.latest_loop_task(loop_id)

    def _launch(self, loop: dict, agent_version: dict, attempt: dict | None,
                open_run: tuple[int, int] | None) -> int:
        loop_id = loop["loop_id"]
        self._check_failures(loop, open_run)

        digest = agent_image(agent_version).digest
        if digest is None:
            raise StepUnavailable

        if attempt is not None and (attempt["state"] in LIVE_TASK_STATES or attempt.get("secret_retained")):
            state = "stopped" if attempt["state"] in LIVE_TASK_STATES else attempt["state"]
            self._store.end_loop_task(loop_id, attempt["attempt"], state, attempt["stop_reason"])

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
            if attempt is not None and attempt["task_arn"]:
                self._stop_ecs_task(ecs, attempt["task_arn"])
            definition = self._task_definition(ecs, digest)
            if not self._store.record_loop_task_arns(
                loop_id, number, task_definition_arn=definition, supervisor_precheck=True,
            ):
                raise LaunchFailed
            reason = "ECS did not confirm the Loop task launch."
            task_arn = self._run_task(ecs, definition, loop, number, secret)
            if not self._store.record_loop_task_arns(loop_id, number, task_arn=task_arn):
                raise LaunchFailed
            return number
        except (BotoCoreError, ClientError, LaunchFailed) as error:
            if isinstance(error, LaunchFailed) and str(error):
                reason = str(error)
            terminal = isinstance(error, ClientError) and terminal_aws_error(error)
            if isinstance(error, ClientError):
                reason = aws_error_reason(error)
            self._store.end_loop_task(loop_id, number, "failed_start", reason, terminal_failure=terminal)
            logger.warning("%s Loop %s, attempt %s.", reason, loop_id, number)
            self._check_failures(loop, open_run)
            raise LoopTaskUnavailable(reason) from None

    def _check_failures(self, loop: dict, open_run: tuple[int, int] | None = None) -> None:
        loop_id = loop["loop_id"]
        tasks = self._store.list_loop_tasks(loop_id)
        if reason := terminal_failure_reason(tasks):
            raise LoopTaskUnavailable(reason, terminal=True)
        if tasks and open_run is not None:
            experiment, number = open_run
            run = self._store.get_run(loop["owner_account_id"], loop_id, experiment, number)
            initial = run.get("loop_task_start_attempt") if run else None
            if run is not None and initial is None:
                # sc-283 associates replacements, not the initial task, with the open Run.
                replacements = [t["attempt"] for t in tasks
                                if (t["experiment_number"], t["run_number"]) == open_run]
                first_replacement = min(replacements) if replacements else None
                before = [t["attempt"] for t in tasks
                          if first_replacement is not None and t["attempt"] < first_replacement]
                initial = max(before) if before else (min(replacements) if replacements else tasks[-1]["attempt"])
                if not self._store.record_run_task_attempt(loop["owner_account_id"], loop_id, experiment, number, initial):
                    raise StepUnavailable
            if initial is not None and tasks[-1]["attempt"] - initial + 1 >= RUN_TASK_LIMIT:
                raise LoopTaskUnavailable(
                    "Three Loop tasks stopped during this Run. Last reason: "
                    + (tasks[-1]["stop_reason"] or "The task is not alive."),
                    run_limit=True,
                )

    async def stop(self, loop_id: str) -> None:
        try:
            await to_thread(self._stop, loop_id)
        except DatabaseError:
            raise StepUnavailable from None

    def _stop(self, loop_id: str) -> None:
        attempt = self._store.latest_loop_task(loop_id)
        if attempt is None:
            return
        terminal = attempt.get("terminal_failure", False)
        state = (attempt["state"] if attempt["state"] not in LIVE_TASK_STATES
                 else "failed_start" if terminal and attempt["first_poll_at"] is None else "stopped")
        self._store.end_loop_task(loop_id, attempt["attempt"], state, attempt["stop_reason"], terminal_failure=terminal)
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
                           "/usr/local/bin/python3", "-c", SUPERVISOR_LAUNCH_CHECK, SUPERVISOR_PATH],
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

    def _run_task(self, ecs, definition: str, loop: dict, attempt: int, secret: str) -> str:
        settings = self._settings
        loop_id = loop["loop_id"]
        size = read_task_size(loop, settings)
        environment = {
            "EVALVE_BACKEND_URL": settings.public_url, "EVALVE_LOOP_ID": loop_id, "EVALVE_LOOP_TASK_SECRET": secret,
            "KITARU_API_URL": settings.kitaru_public_url, "EVALVE_MAX_REPLAYS": str(size.max_replays),
            "EVALVE_POLL_INTERVAL_SECONDS": str(settings.poll_interval_seconds),
            "EVALVE_IDLE_TIMEOUT_SECONDS": str(settings.idle_timeout_seconds),
            "EVALVE_SOFT_LIFETIME_SECONDS": str(settings.soft_lifetime_seconds),
        }
        overrides = {"containerOverrides": [{"name": CONTAINER, "environment": [
            {"name": name, "value": value} for name, value in environment.items()
        ]}]}
        # The image's task definition already carries the configured defaults.
        # https://docs.aws.amazon.com/AmazonECS/latest/APIReference/API_TaskOverride.html
        if (size.cpu, size.memory) != (settings.cpu, settings.memory):
            overrides.update(cpu=str(size.cpu), memory=str(size.memory))
        result = ecs.run_task(
            cluster=settings.cluster, taskDefinition=definition, launchType="FARGATE", count=1,
            networkConfiguration={"awsvpcConfiguration": {
                "subnets": [settings.subnet], "securityGroups": [settings.security_group], "assignPublicIp": "ENABLED",
            }},
            clientToken=sha256(f"{loop_id}:{attempt}".encode()).hexdigest(),
            tags=[{"key": "evalve:loop", "value": loop_id}, {"key": "evalve:attempt", "value": str(attempt)}],
            overrides=overrides,
        )
        tasks = result.get("tasks", [])
        if result.get("failures"):
            reasons = [str(item.get("reason") or "Unknown ECS launch failure") for item in result["failures"]]
            raise LaunchFailed("ECS refused the Loop task launch: " + "; ".join(reasons))
        if len(tasks) != 1 or not tasks[0].get("taskArn"):
            raise LaunchFailed("ECS did not confirm the Loop task launch.")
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
