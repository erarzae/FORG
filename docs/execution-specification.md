# Execution specifications

An execution specification lists the exact commands an operator has approved for a task. **Nothing runs it yet.** The [lifecycle worker](lifecycle-worker.md) can, but nothing starts it, sandbox execution is disabled, and tasks cannot be completed.

It is separate from `TaskPlan`. Plan steps and verification notes are model-written text, and FORG never turns them into commands. Someone has to write the specification.

## Format

```json
{
  "specification_version": 1,
  "allowed_executables": ["pytest", "ruff"],
  "commands": [
    {
      "argv": ["ruff", "check", "apps/api"],
      "working_directory": ".",
      "timeout_seconds": 60,
      "max_output_bytes": 65536,
      "required_verification": false
    },
    {
      "argv": ["pytest", "-q", "tests"],
      "working_directory": "apps/api",
      "timeout_seconds": 300,
      "max_output_bytes": 1048576,
      "required_verification": true
    }
  ]
}
```

Every field is required and no others are accepted. Environment variables cannot be set.

- **Executables.** `allowed_executables` must list exactly the programs the commands use, and each must be supported by FORG.
- **Commands.** The supported forms are `pytest`, `python -m pytest`, `python -m unittest`, `python -m compileall`, `ruff check`, `ruff format --check`, and `mypy`, each with a short list of options. Shells, `python -c`, package managers, and script runners such as `npm` and `make` are refused. The list is in `execution/specification.py`; extending it is a code change.
- **Paths.** Relative to the workspace, using letters, digits, `_`, `.`, and `-`. No part may start with `.`, `-`, or `@`. `.` alone means the current directory.
- **Limits.** At most 20 commands, 600 seconds per command, 1 MiB for each of stdout and stderr, and 3000 seconds in total.
- **Verification.** The last command must be a required verification, so nothing can change after the final check.

## Digest

FORG computes a SHA-256 digest over a canonical JSON document containing the specification, the task ID, the revision number, a digest of the stored plan, and the repository snapshot digest. Formatting does not affect it. Any change to the commands, task, revision, plan, or repository does. Because the revision is included, submitting older content again gives a different digest.

## Approval and revocation

```bash
python -m forg_api.execution.approval submit <task-id> specification.json
python -m forg_api.execution.approval show <task-id>
python -m forg_api.execution.approval approve <task-id> --as <identity>
python -m forg_api.execution.approval revoke <task-id> --as <identity> --reason "<text>"
python -m forg_api.execution.approval history <task-id>
```

`approve` shows every command and `revoke` shows the current approval. Both then ask for a phrase containing the digest and need an interactive terminal. The stated identity, time, and digest are stored, and a revocation also stores its reason.

**`--as` is a statement, not a login.** FORG records who the operator says they are and does not check it. An approval shows that someone with terminal access to the backend confirmed the commands. It is not proof of who that was, or that it was a human.

- Each change creates a new, unapproved revision. Only the latest revision counts, even if it repeats an earlier approved one.
- Submitting and approving are possible only while the task is in `planning` and has a plan. A cancelled task cannot be approved.
- A revoked approval stays revoked. To run the same commands, submit them again, which creates a new revision to approve.
- Revoking works in any task state, and even if the plan has changed or the specification is no longer valid.
- Approvals and revocations are kept as history. The database refuses to change or delete them, except when the whole task is deleted.
- A missing, unreadable, or inconsistent approval or revocation is refused, never ignored.
- `SpecificationRepository.require_approved(task_id)` is the check to make before execution. It validates the content again, recomputes the digest, compares it with the approval, checks for a revocation, and confirms that the plan and repository are unchanged. The worker must repeat it before every command, because an approval can be revoked while work is in progress.

## Limitations

1. **Approval is not authenticated.** FORG's [user accounts](authentication.md) are not connected to approvals, which is also why there is no approval API. Anyone, or any program, able to use a terminal on the backend can approve or revoke under any name.
2. **Write access to the database defeats approval.** The digest is a checksum, not a signature. Together with the database triggers it catches mistakes and partial edits. Someone who can write to the database file can remove the triggers and then forge a specification with a matching approval, change an identity, delete a revocation, or remove newer revisions. Protect the file with operating system permissions. Preventing this would need a signing key kept outside the database.
3. **A passing command does not prove the task is done.** Test tools load code and settings from the repository, so repository content can influence the result. Task completion stays disabled.
4. **Version 2 is different.** It is for [coding executions](coding-execution.md), is approved in the dashboard by the signed-in owner, and allows JavaScript, TypeScript, and Python checks. Everything above is about version 1.
5. **`plan_digest` on an execution run is supplied by its caller.** The worker compares it with the approved digest before every command.
6. **Deleting a task deletes its approval history**, as it does the rest of the task's records.
