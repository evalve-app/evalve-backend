"""The Fargate Loop task lifecycle used by driving calls."""

from asyncio import to_thread
from datetime import datetime, timedelta, timezone

from evalve_backend.loop_steps import StepUnavailable
from evalve_backend.settings import FargateSettings
from evalve_backend.store import Store


class FargateLoopTaskLifecycle:
    def __init__(self, store: Store, settings: FargateSettings):
        self._store = store
        self._settings = settings

    async def ensure_alive(self, loop: dict, *, before_submit: bool) -> None:
        attempt = await to_thread(self._store.latest_loop_task, loop["loop_id"])
        if attempt is not None and self._can_reuse(attempt, datetime.now(timezone.utc), before_submit=before_submit):
            return
        # Until launch is wired, keep the Run pending when there is no usable task.
        raise StepUnavailable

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
