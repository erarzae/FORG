# Accounts, limits and suspension

[Signing in](authentication.md) says who someone is. This page covers what they may then do. The API enforces all of it; the web app only chooses which screen to show.

## Who gets access

1. On someone's first request, the API asks WorkOS which identity they signed in with. It accepts exactly one GitHub identity, and stores GitHub's permanent numeric user ID. Usernames are never used, because they can change owner.
2. With `FORG_SIGNUP_MODE=public`, the default, that registers them. Everyone who can open the site and has a GitHub account gets an account of their own.

An account opens only its own work: see [Ownership](#ownership) and [Limits](#limits). An administrator can [suspend](#suspension) it.

The GitHub ID identifies the account. Someone who deletes their WorkOS user and signs up again gets the same FORG account back, including a suspension.

### Closing registration

Set `FORG_SIGNUP_MODE=invite_only` and restart the API to stop new people from registering, for example during abuse. People who already have access keep it. Anyone new, except an administrator, then needs an invitation. The screens for invitations appear only in this mode.

An administrator enters a GitHub username on the accounts page (`/admin`). The API looks up its numeric ID on GitHub and shows a code once. A code works once, only for that GitHub account, and expires after 1 to 30 days. The database holds only a hash of it. Used and revoked invitations are kept.

### Administrators

Administrators are the GitHub user IDs in `FORG_ADMIN_GITHUB_IDS`. Nothing in the API or the database can make someone an administrator. They cannot be suspended through the API: remove their ID from the setting and restart first.

Administrators manage accounts. They cannot open other people's tasks or repositories.

## Ownership

Every task and repository belongs to the account that created it, and executions, plans and indexes belong to their task. Someone else's record is reported as not found, also to administrators. See [Authorization and isolation](isolation.md). Database triggers stop a record from changing owner, and stop a task from using a repository of another owner.

`FORG_WORKSPACE_ROOT` is a folder on the server, so only administrators' tasks can read it.

### Records from before accounts existed

They have no owner, and no one can see them through the API. After the intended owner has signed in, assign all of them with a local command, from `apps/api`:

```bash
python -m forg_api.auth.claim list
python -m forg_api.auth.claim assign <github-user-id>
```

An assignment cannot be undone.

## Limits

Uses are counted in the database, so all API workers share them. A refused request gets HTTP 429 with `Retry-After`. Set a limit to 0 to block the action.

| Variable | Default | Limits |
| - | - | - |
| `FORG_LIMIT_AUTH_FAILURES_PER_IP` | 30 | Invalid tokens from one address in 10 minutes. Valid tokens are never affected |
| `FORG_LIMIT_INVITATION_ATTEMPTS_PER_USER` | 5 | Codes tried in an hour, in invite-only mode |
| `FORG_LIMIT_INVITATION_ATTEMPTS_PER_IP` | 20 | Codes tried from one address in an hour, in invite-only mode |
| `FORG_LIMIT_TASKS_PER_HOUR` | 30 | New tasks |
| `FORG_LIMIT_REPOSITORY_IMPORTS_PER_HOUR` | 10 | GitHub and ZIP imports together. Selecting an unchanged commit again is free |
| `FORG_LIMIT_GITHUB_CONNECTIONS_PER_HOUR` | 20 | Connections to GitHub started |
| `FORG_LIMIT_GITHUB_REQUESTS_PER_HOUR` | 300 | Repository lists, branches and selections |
| `FORG_LIMIT_INDEXING_BATCHES_PER_HOUR` | 120 | Index batches and inspections together |
| `FORG_LIMIT_PLANS_PER_HOUR` | 20 | Plans requested |
| `FORG_MAX_CONCURRENT_PLANS_PER_USER` | 1 | Plans being made at once |
| `FORG_MAX_CONCURRENT_PLANS` | 4 | The same, for everyone together |
| `FORG_LIMIT_EXECUTIONS_PER_DAY` | 10 | Connectivity checks |
| `FORG_LIMIT_CODING_EXECUTIONS_PER_USER_PER_DAY` | 3 | Code changes |
| `FORG_LIMIT_CODING_EXECUTIONS_PER_DAY` | 20 | The same, for everyone together |
| `FORG_MAX_ACTIVE_EXECUTIONS_PER_USER` | 1 | Unfinished executions |
| `FORG_MAX_ACTIVE_EXECUTIONS` | 2 | Running at once, for everyone together. Further code changes [wait](isolation.md#limits-and-turns) |

A request for an execution needs an `Idempotency-Key` header. Repeating a key returns the first execution, even if it has finished, so a lost answer cannot start a second billable sandbox. The limits are checked in the transaction that records the execution, so parallel requests cannot pass them together. Deleting a task does not give its executions back.

Behind a proxy, addresses come from the last entry of `X-Forwarded-For`, but only if the request came from an address in `FORG_TRUSTED_PROXIES` (default `127.0.0.1,::1`, the local web app).

## Suspension

Suspending an account on the accounts page, with a reason:

1. Marks it as suspended. The API reads this on every request, so all existing sessions are refused at once, in every worker.
2. Cancels its executions. A running worker also checks the owner before each step, and still deletes its sandbox.
3. Ends its WorkOS sessions. If WorkOS cannot be reached, the page says so, and **End sessions** tries again. The account is blocked either way.

Nothing is deleted. Reinstating the account restores access, and both events stay in the audit history.

## Audit history

The accounts page shows administrators' actions, registrations, used and rejected invitations, exceeded limits, and refused attempts by suspended accounts and by people who are not administrators. An identical refusal is recorded once an hour. Database triggers refuse changes and deletions. Tokens, keys, and codes are never recorded.

## Limitations

1. **GitHub as the only method is set in WorkOS.** Keep every other method off in the WorkOS dashboard. FORG checks someone's identities once, when it first sees them, and does not notice a method added later.
2. **Limits by address are weak without a real proxy.** The web app passes on an `X-Forwarded-For` header that the caller sent. Before FORG is reachable from other computers, put it behind a proxy that overwrites that header.
3. **Work that is under way when an account is suspended can finish.** This applies to one plan or index batch, not to executions, which stop at their next step.
4. **An execution that nothing has worked on for 10 minutes no longer takes a place.** If it is resumed later, one more than the limit can be active for a while.
5. **Anyone with write access to the database file can change everything**, including the audit history.
6. **No limit caps the total cost.** Most limits apply to each account, and one person can register several GitHub accounts. Plans, indexing, and executions use your paid Gemini, Pinecone, and Sprites accounts, so set spending limits there too.
7. **The limits are starting points**, not measured ones. The audit history shows who reaches them.
