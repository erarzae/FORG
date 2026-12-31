# Sandbox lifecycle

This is the order any code must follow to create, use, and delete a sandbox. `SandboxProvisioningService` in `execution/sandbox/provisioning.py` implements steps 1–5, and the [lifecycle worker](lifecycle-worker.md) all of them. **Only a requested [connectivity check](connectivity-check.md) starts them**, and `FORG_SANDBOX_ENABLED` stays `false` by default.

The rule behind every step: record the step in the ledger, commit, and only then send the request. A crash then leaves evidence that a request may have been sent.

## Safe sequence

| # | Ledger call | Then |
| - | - | - |
| 1 | `reserve(provider=…, idempotency_key=…, execution_id=…)` | Nothing is sent. The ledger generates the sandbox name. |
| 2 | `begin_create(id)` | Send **one** create for that name. `provider.create` always sends `start: false`. If this call raises, do not create. |
| 3 | `record_created(id, info)` or `record_create_error(id, error)` | Continue only if the returned state is `created`. |
| 4 | `begin_policy(id)` | `provider.set_network_policy(…)`, then `verify_network_policy(…)`, which reads the policy back. |
| 5 | `record_policy_confirmed(id)` | Call only if the policy read back matches exactly. Otherwise call `request_cleanup(id, reason)`. |
| 6 | `begin_run(id, key, command)` | Send the command only if the returned flag is `True`. The ledger refuses runs before step 5. |
| 7 | `finish_run(run_id, result)` or `record_run_error(run_id, error)` | Never resend a command whose outcome is `unknown`. |
| 8 | `request_cleanup(id, reason)` | Call in a `finally` block. `SandboxCleanupService` deletes the sandbox and confirms it is gone. |

Record cancellation too: catch `BaseException` around the create and the command, record it, and re-raise. If the process dies instead, the sandbox is still deleted once its lifetime (`ttl_seconds`, one hour by default) has passed and cleanup runs.

## Provisioning

`provision(idempotency_key=…, execution_id=…)` returns the ledger record. Use the sandbox only if its state is `ready`.

- **Stopped creation.** A new Sprite has unrestricted network access and starts by default, so FORG always sends `start: false`. The provider reference is stored as soon as the create is confirmed. If the provider reports any status other than stopped, no policy is sent and cleanup is queued.
- **Policy application.** `POST /v1/sprites/{name}/policy/network` with exactly `{"rules": [{"domain": "*", "action": "deny"}]}`. A policy without rules is refused before sending, because Sprites treats it as unrestricted access.
- **Retrieval and verification.** `GET` on the same path, which does not wake the Sprite. The answer to the `POST` is not accepted as proof. The policy read back must equal the deny-all policy exactly. Sprites documents no other spelling of it, so nothing is normalized: extra, repeated, or narrowed rules are a mismatch, and unknown fields, `null` values, and repeated JSON keys make the response unusable.
- **Readiness gate.** Only a successful verification moves the record to `ready`, and `begin_run` refuses commands in every other state. The gate is in the ledger: calling `provider.execute` directly would bypass it, so future code must always call `begin_run` first.
- **Repeated and concurrent calls.** One caller wins `begin_create`. Every other call with the same key sends nothing and returns the current record, which may still be in progress. An interrupted provisioning is never resumed; it is cleaned up.

## States

```
requested ─> creating ─> created ─> applying_policy ─> ready
    │            │           │             │             │
    │            │           └─────────────┴─────────────┤
    v            ├─> create_failed                       v
abandoned        └─────────────────────────────> cleanup_pending <─> deleting ─> deleted
```

`deleted`, `create_failed`, and `abandoned` are final, with one exception: if a create that was given up on reports success late, `deleted` reopens as `cleanup_pending`.

## Failure handling

| Failure | Result |
| - | - |
| Create refused, including a name conflict | `create_failed`. Nothing is deleted, because a conflicting sandbox is not ours. |
| Create timed out or was interrupted | `cleanup_pending`. "Not found" is not trusted until 15 minutes after the create was sent. |
| Created sandbox is not stopped | `cleanup_pending` with code `not_stopped`. |
| Policy refused, or its outcome is unknown | `cleanup_pending` with code `policy_apply_failed`. It is not sent again. |
| Policy could not be read, or was unusable | `cleanup_pending` with code `policy_read_failed`. |
| Policy read back is different | `cleanup_pending` with code `policy_mismatch`. |
| Provisioning cancelled, or an unexpected error | `cleanup_pending`, then the error is raised again. |
| Response arrives after cleanup began | Cleanup continues. The sandbox cannot become `ready`. |
| Delete failed or its outcome is unknown | The attempt is stored and retried after 30 seconds, doubling up to an hour. Retries never stop; after five failures the record is flagged. |
| Delete accepted | Checked until the provider answers "not found". Deletion is sent again if the sandbox is still visible after 10 minutes. |
| Delete answers "not found" with no earlier delete that could have worked | Not trusted, because Sprites answers the same when a token cannot see a sandbox. Check the dashboard, then use `cleanup resolve <id>`. |

Provisioning only queues cleanup, in the database. The remote deletion happens when `SandboxCleanupService` runs.

Deleting is safe to repeat. Creating and running commands are not, so the ledger allows each of those once.

## What is stored

Stored: identifiers, states, timestamps, short error codes, and for each command its program name, argument count, environment variable names, timeout, exit code, and output sizes.

Never stored: tokens, argument values, environment values, command output, or provider messages. Because argument values are not stored, a reused run key with different values but the same shape is treated as a repeat and is not run again.

## Remaining limitations

1. **Blocking was tested from the inside on one day.** On 29 December 2026 the [probe](coding-execution.md#checking-the-assumptions-on-a-real-sprite) tried eleven ways to connect out from a real Sprite, and all failed. FORG does not repeat that test for each sandbox; it only reads the policy back.
2. The adapter's create, apply, and read sequence has been tested only against mocks and the fake provider. A manual live test on 2026-12-28 used the same API steps, but not this code.
3. Verification is a single check. A policy changed later by someone else with access to the organization is not noticed.
4. Verification is deliberately strict. If Sprites adds a field to its policy response, provisioning fails and cleans up until FORG is updated.
5. Something must run cleanup regularly. Today it runs only when an operator or a caller of the lifecycle worker starts it, so a failed sandbox can remain until then.
6. Deny-all is the only policy provisioning applies, so commands could not download packages or clone repositories.
