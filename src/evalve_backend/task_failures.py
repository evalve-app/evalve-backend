"""Failure limits and saved Loop-task status. No AWS or Kitaru I/O."""

from datetime import datetime, timedelta

FAILED_START_LIMIT = 3
RUN_TASK_LIMIT = 3


class LoopTaskUnavailable(Exception):
    """No task can serve this step; the caller applies the persisted failure decision."""

    def __init__(self, reason: str, *, terminal: bool = False, run_limit: bool = False):
        super().__init__(reason)
        self.terminal = terminal
        self.run_limit = run_limit


def failed_starts(tasks: list[dict]) -> int:
    count = 0
    for task in reversed(tasks):
        if task["first_poll_at"] is not None:
            break
        if task["state"] == "failed_start":
            count += 1
    return count


def terminal_failure_reason(tasks: list[dict]) -> str | None:
    if tasks and tasks[-1].get("terminal_failure"):
        return tasks[-1]["stop_reason"]
    if tasks and failed_starts(tasks) >= FAILED_START_LIMIT:
        return f"The Loop task did not start {FAILED_START_LIMIT} times. Last reason: {tasks[-1]['stop_reason']}"
    return None


def task_summary(tasks: list[dict], now: datetime, liveness_seconds: int) -> dict:
    count = failed_starts(tasks)
    state, message = "none", None
    if tasks:
        task = tasks[-1]
        if task["state"] == "failed_start":
            state = "start_failed"
            message = (f"The Loop task did not start (start {count} of {FAILED_START_LIMIT} failed): "
                       f"{task['stop_reason']}. Call the status again in a minute.")
        elif task["state"] == "starting":
            state, message = "starting", "The Loop task starts."
        elif (task["state"] == "alive" and task["last_poll_at"] is not None
              and now - task["last_poll_at"] < timedelta(seconds=liveness_seconds)):
            state = "alive"
    return {"state": state, "failed_starts": count, "failed_start_limit": FAILED_START_LIMIT, "message": message}
