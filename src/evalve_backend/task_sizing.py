"""Choose the task resources once at Loop start and read them for each launch."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from evalve_backend.settings import DEFAULT_TASK_CPU, DEFAULT_TASK_MEMORY, DEFAULT_TASK_MAX_REPLAYS, FargateSettings

TaskSizeReason = Literal["default", "sized", "override"]


@dataclass(frozen=True)
class TaskSize:
    cpu: int
    memory: int
    max_replays: int
    reason: TaskSizeReason


@dataclass(frozen=True)
class SizeRange:
    first_session_count: int
    cpu: int
    memory: int
    replay_limit: int | None  # None gives one concurrent Replay per session.
    enabled: bool = False


PILOT_SIZES = (
    SizeRange(1, 1024, 4096, 1),
    SizeRange(2, 2048, 4096, None),
    SizeRange(4, 4096, 8192, None),
    SizeRange(13, 4096, 8192, 12),
    SizeRange(21, 8192, 16384, 12),
)

# Linux Fargate task sizes in CPU units and MiB. Larger tasks use the current Linux platform.
# https://docs.aws.amazon.com/AmazonECS/latest/developerguide/task_definition_parameters.html#task_size
FARGATE_MEMORY = {
    256: (512, 1024, 2048),
    512: range(1024, 4097, 1024),
    1024: range(2048, 8193, 1024),
    2048: range(4096, 16385, 1024),
    4096: range(8192, 30721, 1024),
    8192: range(16384, 61441, 4096),
    16384: range(32768, 122881, 8192),
    32768: (61440, 122880, 249856),
}


def supports_fargate_size(cpu: int, memory: int) -> bool:
    return memory in FARGATE_MEMORY.get(cpu, ())


def default_task_size(settings: FargateSettings | None) -> TaskSize:
    if settings is None:
        return TaskSize(DEFAULT_TASK_CPU, DEFAULT_TASK_MEMORY, DEFAULT_TASK_MAX_REPLAYS, "default")
    return TaskSize(settings.cpu, settings.memory, settings.max_replays, "default")


def choose_task_size(cohort_size: int, settings: FargateSettings | None) -> TaskSize:
    default = default_task_size(settings)
    if settings is None:
        return default
    row = next((row for row in reversed(PILOT_SIZES) if cohort_size >= row.first_session_count), None)
    if row is None or not row.enabled:
        return default
    replays = cohort_size if row.replay_limit is None else min(cohort_size, row.replay_limit)
    return TaskSize(row.cpu, row.memory, min(replays, default.max_replays), "sized")


def read_task_size(loop: Mapping, settings: FargateSettings | None) -> TaskSize:
    saved = loop.get("task_size")
    return default_task_size(settings) if saved is None else TaskSize(**saved)
