# Sandbox lifecycle worker

The [connectivity check](connectivity-check.md) reuses this worker for one fixed command, and [coding executions](coding-execution.md) extend it. Both can be started through the API, and each worker claims only its own kind. Everything below is about approved specifications.

`SandboxLifecycleWorker` in `execution/lifecycle.py` takes one execution from claim to cleanup, using the [approved specification](execution-specification.md) and the [sandbox lifecycle](sandbox-lifecycle.md).

**Nothing starts it.** There is no API route, command, or background task for it, nothing in FORG creates executions of approved commands, and `create_lifecycle_worker` refuses while `FORG_SANDBOX_ENABLED=false`.

## What one call does

`run_once()` processes at most one execution:

1. Claim it and take its lease.
2. Check the lease, cancellation, and approval. Without a valid approval no sandbox is created.
3. Pack and verify the task's repository snapshot. An unusable repository creates no sandbox.
4. Provision through `SandboxProvisioningService`, and continue only if the ledger says `ready`.
5. Record the sandbox on the execution. It can never be replaced by another.
6. [Transfer the repository](repository-transfer.md) and verify it inside the sandbox.
7. Run the approved commands in order, and stop at the first that does not succeed.
8. Confirm from the ledger that the transfer and every command succeeded, check approval again, and mark the *execution* `succeeded`.
9. Queue the sandbox for deletion and delete whatever is due.

For these runs of approved commands, the task's status never changes: success means only that the commands succeeded. The task of a *coding* execution [follows it](coding-execution.md#the-status-of-the-task).

## Before every command

The worker reads everything from the database again: the lease, cancellation, the approval and any revocation, the specification and its digest, the plan and repository snapshot, and whether the execution's `plan_digest` equals the approved digest. It repeats these checks inside the transaction in which `begin_run` records the command. A revocation, cancellation, or takeover is therefore either committed first, and the command is refused, or comes after the command was recorded for sending.

An approval older than 24 hours counts as expired (`approval_max_age`).

## Limits

- **Time.** The approved limit is sent to the provider. The worker also stops waiting after that limit plus a short grace period, and records the outcome as unknown.
- **Output.** The approved limit applies to stdout and stderr separately, never above 1 MiB each. Longer output is cut and recorded as truncated. If a provider returns more than was approved, the command fails. Output itself is never stored.

## Leases and recovery

The lease is renewed while the worker waits for the provider. Every write to the execution requires it. A worker that loses it stops, and leaves the execution and a ready sandbox to the next worker.

| Found by the next worker | Result |
| - | - |
| Command recorded as succeeded | Skipped; the next one runs |
| Command sent, result not recorded | `command_outcome_unknown`; never sent again |
| Transfer recorded as succeeded | Skipped; the next command runs |
| Transfer started, success not recorded | `repository_transfer_unknown`; nothing is sent again |
| Provisioning not finished | `sandbox_not_ready`; no second sandbox is created |
| Execution ended, sandbox not cleaned up | Sandbox is queued for deletion |

After four claims an execution fails as `worker_interrupted`, or ends as cancelled if that was requested.

## Cancellation

Checked before and after provisioning, at every stage change, before each upload, before each command, and in the final state change. A command that is already running is not interrupted, so stopping can take up to its time limit.

## Limitations

1. **Approved commands of this kind have never run on a real Sprite.** The transfer and the isolation they use [have](coding-execution.md#checking-the-assumptions-on-a-real-sprite).
2. **A revocation cannot recall a command that was already sent.**
3. **After an execution ends, its task cannot be cancelled through the API**, unless a new execution is active. A planned task can still be deleted, which also removes its finished executions; the sandbox ledger is kept. `TaskManager.cancel` deliberately lets a finished execution win, and the worker does not change the task. Decide how a finished execution should affect its task before anything creates executions.
4. **Nothing schedules `run_once()`.** Interrupted runs and due Sprites are handled by the API's recovery loop.
5. **Approval is not authenticated**, and write access to the database defeats it. See the specification document.
