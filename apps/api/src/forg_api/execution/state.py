from forg_api.agent.state import TaskStatus
from forg_api.execution.models import ExecutionState


TERMINAL_EXECUTION_STATES = {
    ExecutionState.SUCCEEDED,
    ExecutionState.FAILED,
    ExecutionState.CANCELLED,
    ExecutionState.CLEANUP_FAILED,
}

VALID_EXECUTION_TRANSITIONS: dict[ExecutionState, set[ExecutionState]] = {
    ExecutionState.ACCEPTED: {
        ExecutionState.PROVISIONING,
        ExecutionState.CANCELLING,
        ExecutionState.FAILED,
    },
    ExecutionState.PROVISIONING: {
        ExecutionState.PREPARING,
        ExecutionState.CANCELLING,
        ExecutionState.FAILED,
    },
    ExecutionState.PREPARING: {
        ExecutionState.RUNNING,
        ExecutionState.CANCELLING,
        ExecutionState.FAILED,
    },
    ExecutionState.RUNNING: {
        ExecutionState.VERIFYING,
        ExecutionState.CANCELLING,
        ExecutionState.FAILED,
    },
    ExecutionState.VERIFYING: {
        ExecutionState.SUCCEEDED,
        ExecutionState.CANCELLING,
        ExecutionState.FAILED,
    },
    ExecutionState.CANCELLING: {
        ExecutionState.CANCELLED,
        ExecutionState.CLEANUP_FAILED,
        ExecutionState.FAILED,
    },
    ExecutionState.SUCCEEDED: set(),
    ExecutionState.FAILED: set(),
    ExecutionState.CANCELLED: set(),
    ExecutionState.CLEANUP_FAILED: set(),
}


def task_status_of(
    state: ExecutionState, *, verified: bool, cancellation_requested: bool
) -> TaskStatus | None:
    """What the task of a coding execution is in while the execution is in ``state``.

    None leaves the task as it is: one that is being stopped still occupies its task.
    """
    match state:
        case (
            ExecutionState.ACCEPTED
            | ExecutionState.PROVISIONING
            | ExecutionState.PREPARING
            | ExecutionState.RUNNING
        ):
            return TaskStatus.EXECUTING
        case ExecutionState.VERIFYING:
            return TaskStatus.TESTING
        case ExecutionState.CANCELLING:
            return None
        case ExecutionState.SUCCEEDED:
            # Changes whose behavior nothing tested complete no task. It stays open.
            return TaskStatus.COMPLETED if verified else TaskStatus.PLANNING
        case ExecutionState.CANCELLED:
            return TaskStatus.CANCELLED
        case _:
            return TaskStatus.CANCELLED if cancellation_requested else TaskStatus.FAILED


class InvalidExecutionTransitionError(ValueError):
    pass


def require_execution_transition(
    current: ExecutionState, target: ExecutionState
) -> None:
    if target not in VALID_EXECUTION_TRANSITIONS[current]:
        raise InvalidExecutionTransitionError(
            f"Cannot transition execution from '{current.value}' to '{target.value}'."
        )
