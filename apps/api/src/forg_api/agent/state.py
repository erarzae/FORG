from enum import StrEnum


class TaskStatus(StrEnum):
    QUEUED = "queued"
    ANALYZING = "analyzing"
    PLANNING = "planning"
    EXECUTING = "executing"
    TESTING = "testing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_STATES = {
    TaskStatus.COMPLETED,
    TaskStatus.FAILED,
    TaskStatus.CANCELLED,
}

VALID_TRANSITIONS: dict[TaskStatus, set[TaskStatus]] = {
    TaskStatus.QUEUED: {TaskStatus.ANALYZING, TaskStatus.CANCELLED, TaskStatus.FAILED},
    TaskStatus.ANALYZING: {TaskStatus.PLANNING, TaskStatus.CANCELLED, TaskStatus.FAILED},
    TaskStatus.PLANNING: {TaskStatus.EXECUTING, TaskStatus.CANCELLED, TaskStatus.FAILED},
    TaskStatus.EXECUTING: {TaskStatus.TESTING, TaskStatus.CANCELLED, TaskStatus.FAILED},
    TaskStatus.TESTING: {TaskStatus.COMPLETED, TaskStatus.CANCELLED, TaskStatus.FAILED},
    TaskStatus.COMPLETED: set(),
    TaskStatus.FAILED: set(),
    TaskStatus.CANCELLED: set(),
}


# What a verified, failed, or interrupted execution leaves behind may be tried again with a
# new approval, which only creating that execution does. A cancelled task is final.
RETRYABLE_STATES = {TaskStatus.COMPLETED, TaskStatus.FAILED}


def can_transition(current: TaskStatus, target: TaskStatus) -> bool:
    return target in VALID_TRANSITIONS[current]
