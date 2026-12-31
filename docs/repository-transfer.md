# Repository transfer

Before any approved command runs, the [lifecycle worker](lifecycle-worker.md) places the task's repository snapshot in the sandbox under `/workspace`. The code is in `execution/sandbox/transfer.py` and `execution/lifecycle.py`. As with the worker, **nothing starts it**, and `FORG_SANDBOX_ENABLED` stays `false` by default.

## Steps

1. **Read and check.** Before a sandbox exists, the worker reads each file of the snapshot once and computes the snapshot digest again from those exact bytes. It must equal the digest covered by the approval.
2. **Pack.** Files go into one archive with a list of their SHA-256 hashes. It holds only plain files and directories.
3. **Record.** One ledger entry, `repository-transfer`, is written in the same transaction that checks the lease, cancellation, approval, snapshot digest, and that the sandbox is `ready`.
4. **Confirm the network policy** again by reading it from the provider.
5. **Upload** the archive in parts of 4 MiB, one at a time. Every check of step 3 is repeated before each part.
6. **Install.** One fixed command checks the archive hash, unpacks into a private directory, checks that the files and the hash list match exactly, checks every hash, and only then moves the result to `/workspace`.

If any check fails, or a search for files fails, the command stops before that move. A partial upload therefore never becomes `/workspace`.

## Who runs what

**The installer runs as root.** The uploaded files, and the directory that holds `/workspace`, belong to root. The installer is fixed text in FORG, is not part of the approved specification, and runs nothing from the repository. It uses only programs in `/usr/bin`, named by their full paths, plus `/bin/sh`. On the standard Sprites image it then gives the files to the `sprite` user.

**Repository code never runs as root.** Every approved command runs as user `64137`, with no capabilities and no way to gain privileges, in its own process, mount, and network namespaces. It sees only its loopback network, an empty environment apart from fixed settings, and none of the Sprite's management sockets. If any part of that isolation cannot be set up, the command does not start. This matters because the image's own `sprite` user can become root without a password and can reach the management socket.

The installer also keeps a copy of the snapshot that only root can read, which is what [coding executions](coding-execution.md) compare changes with.

In the code, only `RootSandboxCommand` can ask for root; an ordinary `SandboxCommand` cannot. Files can be written only below the staging directory `/var/lib/forg-transfer`.

## What is left out or refused

| Content | Result |
| - | - |
| Credential files, such as `.env`, keys, and names containing `token` or `secret` | Left out and counted |
| Directories `.git`, `.ssh`, `.aws`, `.azure`, `.kube`, `credentials`, `keys`, `private`, `secrets` | Left out and counted |
| Files containing a private key or a recognised provider token | Left out and counted |
| Links, junctions, special files, unsafe paths | `repository_unsafe` |
| More than 5,000 files, 8 MiB in one file, or 64 MiB in total | `repository_too_large` |
| A snapshot that is missing or changed | `repository_unavailable` |

A task without a repository transfers nothing. The configured `FORG_WORKSPACE_ROOT` is never transferred.

## Failures

No request is repeated. Any failure ends the execution and queues its sandbox for deletion, and a new execution gets a new sandbox. `repository_transfer_failed` means that the transfer was refused or failed a check; `repository_transfer_unknown` means that its outcome could not be determined.

## Which Sprites API is used

Files are sent with `PUT /v1/sprites/{name}/fs/write` in API version `2026-12-01`. Checked on 28 December 2026:

- The [reference](https://docs.fly.io/sprites/api/2026-12-01/filesystem/write-a-file) marks it deprecated and recommends `cat` or `rsync` over exec, or SFTP.
- It is still in the current API version, the [SSH guide](https://docs.fly.io/sprites/sprites-2/ssh#without-ssh) and [quickstart](https://docs.fly.io/sprites/quickstart) still give it as the way to write a file over HTTP, and no removal date was found.
- The HTTP exec request has no field for input, and arguments are [limited](https://docs.fly.io/sprites/sprites-2/sdks) to 128 of 8 KB each. SFTP needs an SSH key registered with the organization, which would be a new credential.

Only `SpritesSandboxProvider.write_file` depends on it. SFTP is the likely replacement.

## Limitations

1. **Tested on real Sprites only with a small built-in repository**, by the [probe](coding-execution.md#checking-the-assumptions-on-a-real-sprite).
2. **Name rules are broad but incomplete.** Files such as `.docker/config.json`, `.envrc`, and `prod.tfvars` are not recognised as credentials. A source file such as `token.py` is left out, which can make a repository's own tests fail. The event records how many files were left out, not which.
3. **Credential detection in contents recognises known formats only.**
4. **Executable bits are lost**, because snapshots do not record them.
5. **Dependencies are not installed**, and the deny-all policy blocks downloading them.
6. **A request that was already sent cannot be recalled** by a cancellation or revocation. Nothing further is sent after it.
