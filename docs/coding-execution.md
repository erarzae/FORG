# Coding executions

FORG can carry out an approved plan: it edits the task's repository snapshot in a temporary Fly.io Sprite, runs the approved checks, and shows the changes for review. The agent itself [runs inside that Sprite](sprite-agent.md). It never changes the stored snapshot, sends nothing to GitHub, and never marks the task as completed.

**Connected repositories are locked.** While FORG is being tested, code changes work only on its own [synthetic repositories](#synthetic-repositories). Without `FORG_CODING_ON_CONNECTED_REPOSITORIES=true`, the API refuses to store or start one for any other repository, and the worker checks it again before every step. The dashboard says so.

Once it is unlocked, every developer can start one, but only for their own task and for a repository they connected through the [GitHub App](github-app.md). Administrators get no permission for other people's repositories. [Authorization and isolation](isolation.md) describes these rules, consent, the daily limits, and the queue. Starting one also needs a planned task, both Sprites switches, `SPRITES_TOKEN`, and a [model connector](sprite-agent.md#setting-up-the-connectors).

## Approval

Each run needs its own approval by the signed-in owner of the task:

1. **Prepare code changes** suggests files from the plan, and checks from [what FORG detects](#detection).
2. **Review before approving** stores the choice as a [specification](execution-specification.md), version 2, and shows it exactly as stored: files, deletion, checks, and corrections.
3. **Approve and run** sends its digest. FORG records the approver's account, the time, and that exact content, then starts one run. A database index makes a second run of the same approval impossible.

The digest covers the user, the task description, the repository with its branch, commit, and snapshot, the plan, the files, and the checks. The review shows them. If any of them changes, the approval is invalid, and the worker checks that again before every step. Specifications stored before 30 December 2026 did not cover the user, description, and branch, so they are refused and must be reviewed again.

| May be approved | Limit |
| - | - |
| Files | 1–20 paths. Never credentials, `.git`, CI configuration, lockfiles, npm settings, or a file that seems to contain a credential |
| Checks | 1–20 of the commands below, 600 seconds together |
| Corrections after a failed check | 0–2 |

A file that decides what an approved command runs, such as `package.json` for npm scripts or `pyproject.toml` for Python tests, cannot be changed in the same run.

## Detection

`repository_inspection/ecosystems.py` reads manifests and code, and runs nothing. It finds every project in a repository with its languages, frameworks, build system, package manager, manifests, lockfiles, entry points, and commands. Planning uses it for the task's own branch snapshot, without anyone asking for an inspection first.

| Ecosystem | Checks | Without packages |
| - | - | - |
| JavaScript, TypeScript | `npm run` with test, type check, lint, or build scripts; `node --test` | `node --check`; for TypeScript, Node.js's own parser. Not for JSX and TSX |
| Python | `unittest`, `pytest` | `compileall` |
| Go, Rust, Java, PHP, Ruby, and others | Recognised only | |

Another language is one more class in `ECOSYSTEMS`, and its command forms in `execution/specification.py`.

## Missing packages

FORG installs nothing and never opens the network. It compares the packages that a project declares with what the snapshot contains. A check that needs a missing one cannot be approved, and FORG says that it requires a dependency strategy. This includes scripts that start a program which only a package provides, such as `tsc`.

Checks that need no packages still work. The result says what they can show:

| Result | Meaning |
| - | - |
| Syntax only | The changed files can be parsed. Nothing shows that they work |
| Partial | Some tests ran, but the repository declares packages that are missing |
| Checks | Every approved check ran in a project without missing packages |
| None | No approved check applied, for example because the file was deleted |

## What a run does

This is the default, `FORG_AGENT_RUNTIME=sprite`:

1. **Create a Sprite** with the deny-all network policy, and [transfer the snapshot](repository-transfer.md).
2. **Let the agent work in it.** [It](sprite-agent.md) reads files, calls the model through a Sprites connector, edits approved files, runs the approved checks, and corrects itself as often as the approval allows.
3. **Verify its proposal from scratch.** The backend checks every path and size, and a fixed script writes the files again. Git compares them with a copy that only root can read, before any repository code runs on them. The backend compares Git's answer with the contents it sent.
4. **Run every check again** without root, capabilities, network, or access to the Sprite's management sockets. Only these results count.
5. **Inspect the workspace.** If a check replaced a changed file, its result proves nothing and the run fails. Other altered files are listed, but are not part of the changes.
6. **Store the result** in the same transaction that ends the run, which needs the current lease, and delete the Sprite.

With `FORG_AGENT_RUNTIME=backend`, the older loop calls the model from the API process instead. FORG never switches between the two by itself:

1. **Generate.** The backend sends Gemini the task, the plan, the permitted files, and what was detected, and other text files up to 200,000 characters, the most relevant first. Files with credentials are left out. The answer is only a proposal: every path, edit, and size is checked, and one unusable answer may be corrected. No Sprite exists yet, so a failure here costs none.
2. **Create a Sprite** with the deny-all network policy, and [transfer the snapshot](repository-transfer.md).
3. **Write the changes** with a fixed script. Git compares them with a copy that only root can read, before any repository code runs on them. The backend compares Git's answer with the contents it sent.
4. **Run the checks** without root, capabilities, network, or access to the Sprite's management sockets. Every process ends with its command.
5. **Correct** the changes if a check failed and the approval allows it. Each round starts again from a clean workspace.
6. **Inspect the workspace.** If a check replaced a changed file, its result proves nothing and the run fails. Other altered files are listed, but are not part of the changes.
7. **Store the result** in the same transaction that ends the run, which needs the current lease, and delete the Sprite.

In both, no key or token of FORG ever enters the Sprite.

## The status of the task

The task follows its newest coding execution. Both change in one database transaction, which needs the worker's current lease, so a worker that lost its lease can change neither.

| Execution | Task |
| - | - |
| Approved, provisioning, preparing, running | `executing` |
| Verifying | `testing` |
| Succeeded, and the backend's own tests or build passed | `completed` |
| Succeeded, but only syntax or nothing could be checked | `planning`: it stays open |
| Failed, or interrupted | `failed`, with the reason |
| Cancelled, by stopping the run or the task | `cancelled` |

While an execution is being stopped, the task keeps its status until it has stopped. After a crash it shows the last known status, until recovery ends the run about two and a half minutes later at most.

A `completed` or `failed` task can be run again after a new review and approval, which starts a new execution and leaves the earlier ones as they were. A `cancelled` task is final. Nothing else can complete a task, and a connectivity check never changes one. Tasks whose execution ended before this rule existed keep the status they had.

## Stopping and recovery

An execution also stops by itself if its owner is suspended, withdraws consent, or loses access to the repository on GitHub.

**Stop** is noticed within about two seconds, even during a command. The running request is abandoned and the Sprite deleted.

Every API process looks for leftovers at startup and every 30 seconds. It ends runs whose worker disappeared, about a minute after their lease, and deletes due Sprites. An interrupted run is never continued; it needs a new approval. If the provider is not configured, Sprites stay recorded as not deleted, and `python -m forg_api.execution.sandbox.cleanup list` shows them.

## Synthetic repositories

`apps/api/tests/fixtures/repositories/` holds small projects made for testing FORG: a Node.js service, a Python service, both languages in one repository, common frameworks with missing packages, and awkward cases. **A user's repository is never used for testing.** Automated tests run the whole workflow on them with real Git, tests, and builds, but no Sprite.

The same workflow with the real model and a real Sprite, in a separate database and storage folder (`~/.forg/trials`):

```bash
python -m forg_api.execution.trial prepare node-service --task "Add ..."   # no Sprite
python -m forg_api.execution.trial run <task-id> --approve <digest> --create-one-billable-sandbox
```

Only snapshots that are identical to these repositories are accepted.

## Checking the assumptions on a real Sprite

```bash
python -m forg_api.execution.probe --create-one-billable-sandbox
```

This uses a small repository that is part of FORG, never a user's. On 29 December 2026 it confirmed on a real Sprite: transfer, permissions, reading files back, Node.js, the three kinds of checks, that repository code has no privileges and cannot reach the management sockets, that eleven ways of connecting out were blocked (both by the isolation and by the provider's policy alone), and deletion.

## Limitations

1. **The agent inside the Sprite has completed one task on a real Sprite**, on 30 December 2026, on the synthetic `node-service` and with both corrections. An earlier attempt with one correction failed its tests. See also [its own limitations](sprite-agent.md#limitations).
2. **Some steps have not run on a real Sprite yet:** a second session of the agent after the backend's verification failed, the time limit, and the output limit. Automated tests cover them with real Git on this computer. The rest was confirmed on real Sprites with the synthetic `node-service` on 30 December 2026: transfer, edits, corrections, diff, checks, deletion, **Stop**, and recovery from a frozen worker.
3. **No dependencies are installed**, so most real projects can only have their syntax checked. Whether the Sprite image provides packages such as `pytest` is not known, so FORG assumes that it does not.
4. **Checks prove only what they check.** A script can be weak, and code can behave differently while tested. `completed` means that the approved checks passed in the backend's own verification, not that the task was done right. [What the agent must say about its tests](sprite-agent.md#passed-tests-are-not-proof) helps to see gaps. Read the changes.
5. **Generated code can be wrong or harmful.** Repository files can contain text that tries to steer the model. The approval limits which files it can touch, not what it writes in them.
6. **Results stay in FORG.** There is no way yet to apply them to a repository.
7. **Detection reads files; it does not run them.** `setup.py` and unusual scripts are reported as unknown instead of guessed.
