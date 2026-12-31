# Authorization and isolation

FORG is a lab for many independent developers. Each one works with their own repositories, and this page describes what keeps them apart.

## Who may do what

| Action | Who |
| - | - |
| Open, plan, index, or delete a task or repository | Its owner |
| Approve and start code changes | The task's owner, for a repository they connected through the GitHub App |
| Open results and executions | The task's owner |
| Run a [connectivity check](connectivity-check.md) | An administrator, on their own task |
| Manage accounts | An administrator |

**An administrator is an ordinary developer here.** Being one gives no access to anyone else's tasks, repositories, or results, and no permission to run code for them. Someone else's record is reported as not found.

## Starting code changes

`execution/authorization.py` holds the rule, and the API and the worker both apply it. All of this must be true:

1. The person signed in, has access, and is not suspended.
2. They own the task and its repository, and that repository is not being deleted.
3. They [agreed](#consent) to how content is processed.
4. `FORG_CODING_ON_CONNECTED_REPOSITORIES=true`. It is `false` by default.
5. The repository came through the GitHub App. ZIP files and public URLs can be planned but not changed, because nothing shows that the person may use them.
6. The connected GitHub account is the one they sign in with, and GitHub says now that it can read the repository through the App. Read access is enough: FORG sends nothing to GitHub.
7. They approved this exact [specification](coding-execution.md#approval).

| Where | What it checks |
| - | - |
| Routes | The session, the owner, consent, and limits |
| Service | The whole rule, without relying on the routes |
| Database | Triggers refuse an execution that anyone but the owner asked for, and later changes to who asked or approved |
| Worker | The whole rule and the approval again, from the database and GitHub, without relying on the request |

The worker asks GitHub before it starts, before it sends content to Gemini, before it creates a Sprite, during the transfer, before it stores the result, and every 60 seconds in between. Ownership, suspension, consent, and the switch are also read before every step. If any answer is no, or GitHub cannot be reached, it stops, stores no result, and deletes the Sprite. The audit history records each request, approval, and refusal.

## Consent

Before the first repository is added, the dashboard shows which content goes to Google Gemini, Pinecone, and Fly.io Sprites. The API refuses to import, attach, inspect, index, plan, or change code without an answer to the current text. Raise `CONSENT_VERSION` in `storage/consent_repository.py` when its meaning changes, and everyone is asked again.

Withdrawing stops new work and ends running executions. It deletes nothing.

## The search index

| Content | Namespace | Shared |
| - | - | - |
| Project code | `project-code--<owner>` | No |
| Project documentation | `project-docs--<owner>` | No |
| Project memory | `project-memory--<owner>` | No |
| Global memory | `global-memory` | Yes, and it refuses source paths |

The owner always comes from the task's record, never from the request. Every search also filters by owner, project, and repository, and FORG checks these again on each match before it uses the excerpt against the stored snapshot. So a changed ID or filter finds nothing.

**Before schema version 16, everyone shared one namespace per category.** Those vectors stay where they are until their owner deletes the repository. Plans no longer search them, so a repository that was indexed earlier must be indexed again.

## Deleting a repository

**Delete** in the Workspace panel, or `DELETE /api/v1/repositories/{id}?include_tasks=true`, removes the snapshot, its vectors in the owner's and the older shared namespaces, and the tasks that used it with their plans and results. The API refuses if there are tasks and the request does not include them, or while work on the repository is under way. GitHub is not changed.

The repository is marked first, which blocks every other use and cannot be undone. The vectors go next, then the files, and the records last. If Pinecone or the disk fails, the repository stays listed as **Deletion is not finished**, and the same request continues. Nothing is deleted without the owner's request.

The audit history keeps that a repository was deleted. The sandbox ledger keeps its technical records, which contain no content.

## Limits and turns

| Variable | Default | Limits |
| - | - | - |
| `FORG_LIMIT_CODING_EXECUTIONS_PER_USER_PER_DAY` | 3 | Code changes that one developer starts in 24 hours |
| `FORG_LIMIT_CODING_EXECUTIONS_PER_DAY` | 20 | The same, for everyone together |
| `FORG_MAX_ACTIVE_EXECUTIONS_PER_USER` | 1 | Unfinished executions of one developer |
| `FORG_MAX_ACTIVE_EXECUTIONS` | 2 | Executions running at once. More wait in the queue |

Restart the API after a change. The limits are counted in the transaction that records the execution, so simultaneous requests cannot pass them. A repeated request returns the first execution and costs nothing. A refused one costs nothing. Deleting a task gives nothing back, and neither does a run that fails.

When a place becomes free, the next one belongs to the developer with the fewest running executions, then the fewest in the last 24 hours, then to the oldest request. A waiting execution is checked again when it starts.

## Limitations

1. **One Pinecone index and one API key hold everyone's vectors.** The namespaces separate developers in FORG, not from someone who has the key.
2. **Pinecone deletes with a short delay.** Vectors can exist for a moment after FORG reports the deletion.
3. **Providers keep data under their own terms.** FORG cannot delete what Gemini, Pinecone, or Fly.io log.
4. **An account cannot be deleted yet**, only suspended. Its owner can delete each repository first.
5. **A step under way when access ends is not undone.** One request to Gemini or one index batch can finish. An index batch started before access was lost on GitHub runs to its end.
6. **All developers share the 20 a day.** One person with several GitHub accounts can use more than 3.
7. **SQLite and the files belong to the server.** Whoever can write to them can change everything, so the server must be trusted.
