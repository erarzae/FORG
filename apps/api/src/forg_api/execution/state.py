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


class InvalidExecutionTransitionError(ValueError):
    pass


def require_execution_transition(
    current: ExecutionState, target: ExecutionState
) -> None:
    if target not in VALID_EXECUTION_TRANSITIONS[current]:
        raise InvalidExecutionTransitionError(
            f"Cannot transition execution from '{current.value}' to '{target.value}'."
        )
