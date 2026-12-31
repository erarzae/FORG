# Connectivity check

The connectivity check proves that FORG can run a command in a real Fly.io Sprite and get its result back. It runs exactly this, and nothing a caller sends can change it:

```
printf 'FORG_SPRITES_EXECUTION_OK\n'
```

It does not work on the task, and it sends no repository files. The code is in `execution/connectivity.py`; it reuses the [lifecycle worker](lifecycle-worker.md), so leases, cancellation, the deny-all network policy, the ledger, and cleanup all apply.

## Turning it on

All of these must be set on the backend, followed by a restart of the API:

| Setting | Value |
| - | - |
| `SPRITES_TOKEN` | A Sprites organization token |
| `SPRITES_ENABLED` | `true` |
| `FORG_SANDBOX_ENABLED` | `true` |

If one is missing, requests are refused with HTTP 503 and a message naming it. Nothing is recorded or sent. FORG never runs the command on its own computer instead.

## Running it

Open a queued or planned task in the dashboard and select **Run connectivity check**, or use the API:

- `GET /api/v1/execution/status`: whether a check can be requested. It does not contact Fly.io.
- `POST /api/v1/tasks/{id}/executions` with `{"kind": "connectivity_check"}`: requests a check and answers at once. It needs an `Idempotency-Key` header and counts towards the [limits](accounts.md#limits).
- `GET /api/v1/tasks/{id}/executions/latest`: the state and result.

Each check creates one Sprite, runs the command, deletes the Sprite, and waits up to two minutes for confirmation that it is gone. Checks run one at a time; others stay queued.

## What counts as success

Exit code 0 **and** exactly the expected output. Anything else is a failure with its own code, such as `command_failed`, `command_timed_out`, `unexpected_output`, or `sandbox_not_ready`.

The output of this one command is stored in the execution's event log, at most 150 bytes for each of stdout and stderr. Text that looks like a credential is replaced with `(withheld)`. Output of any other command is still never stored.

## First verified live run

On 29 December 2026 a check ran on a real Sprite for the first time. FORG's database recorded (times in UTC):

| Step | Time | Result |
| - | - | - |
| Sprite created, stopped | 10:11:01 | Confirmed by the Sprites API |
| Network locked down | 10:11:05 | Deny-all policy applied, then read back and matched exactly |
| Command finished | 10:11:08 | Exit code 0 after 2,769 ms, including starting the Sprite |
| Output | | stdout was exactly `FORG_SPRITES_EXECUTION_OK` and a newline; stderr was empty |
| Sprite deleted | 10:11:19 | The API no longer found it |

The execution is `61634994-366e-4240-9a71-6dcbadb757ed`, using API version `2026-12-01`. Two earlier checks that day were refused with `sandbox_authentication_error` before a Sprite existed. The token in use had expired; replacing it and restarting the API fixed it.

## Limitations

1. **This proves only one path.** [Coding executions](coding-execution.md) rely on more, which a separate probe checks.
2. **Only administrators can start a check**, and only on their own tasks, because it creates a billable Sprite.
3. **A restart in the middle leaves a check interrupted.** The dashboard then offers to resume it. A command that was already sent is never sent again. Until then its Sprite may still exist; `python -m forg_api.execution.sandbox.cleanup list` shows it.
4. **A check on a queued task fixes that task's repository choice**, because the database locks it once an execution exists.
5. **A restart is needed** for the switches to take effect, in both directions.
6. **Duration includes starting the Sprite**, because Sprites does not report the command's own duration.
