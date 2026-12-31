# GitHub App: choosing repositories

The new task box lets someone connect GitHub, choose a repository and a branch, and plan a task there. FORG reads the code through a GitHub App.

This is separate from [signing in](authentication.md). WorkOS identifies the person; the App only reads repositories. Neither uses the other's credentials, and connecting GitHub never signs anyone in. The connected account must be the one that the person signs in with; FORG refuses another one and ends its authorization. Without the settings below, the box says that GitHub is not configured, and public URLs, ZIP files and text-only tasks still work.

## Setting it up

1. On GitHub, open **Settings → Developer settings → GitHub Apps → New GitHub App**. Use a new App, not the one that WorkOS signs people in with.
2. Fill in:

   | Field | Value |
   | - | - |
   | Homepage URL | `http://localhost:3000` |
   | Callback URL | `http://localhost:3000/github/callback` |
   | Expire user authorization tokens | On |
   | Request user authorization (OAuth) during installation | Off |
   | Setup URL | `http://localhost:3000/github/done` |
   | Redirect on update | On |
   | Webhook → Active | Off |
   | Repository permissions → Contents | Read-only |
   | Repository permissions → Metadata | Read-only |
   | Where can this App be installed? | "Only on this account" for yourself; "Any account" for other users and organizations |

   Give it no other permission. The addresses must match `FORG_WEB_ORIGIN`.
3. Generate a client secret and a private key. GitHub downloads the key as a `.pem` file. Keep it outside the repository, readable only by you.
4. Make an encryption key: `python3 -c "import base64,os; print(base64.b64encode(os.urandom(32)).decode())"`
5. Set these in the root `.env`, then restart the API and the web app. All but the slug and client ID are secrets, or say where one is. None of them belongs in `apps/web/.env.local`.

   | Variable | Value |
   | - | - |
   | `FORG_GITHUB_APP_CLIENT_ID` | The App's client ID, which starts with `Iv` |
   | `FORG_GITHUB_APP_CLIENT_SECRET` | The client secret |
   | `FORG_GITHUB_APP_SLUG` | The last part of the App's address, `github.com/apps/<slug>` |
   | `FORG_GITHUB_APP_PRIVATE_KEY_PATH` | The full path of the `.pem` file, as the API sees it. In WSL: `/home/...` or `/mnt/c/...` |
   | `FORG_CREDENTIAL_KEY` | The encryption key from step 4 |

Replacing `FORG_CREDENTIAL_KEY` makes the stored tokens unreadable, so everyone has to reconnect. Nothing else is lost.

## Who can use which repository

FORG asks GitHub each time, and needs three answers: the person can see the installation, the installation includes the repository, and the person can read the repository. So an App installed on an organization shows a member only what that member can already open. Installation and repository IDs from the browser only say what to check, and the `installation_id` that GitHub adds to the setup URL is ignored, because anyone can change it.

This is checked when listing, selecting, loading branches, and again when a task is submitted or gets a repository. A saved snapshot belongs to one FORG account, like every other repository.

## Credentials

- **The user's tokens** are encrypted with AES-256-GCM in the database, bound to the account. An access token lasts 8 hours. FORG renews it when needed, once, even if several requests need it together.
- **Installation tokens** are made for one repository with read-only contents, used for that request, and never stored.
- **The browser** gets none of them. They are not logged, and the audit history records only that someone connected or disconnected.
- **Connecting** uses PKCE and a state that works once, for 10 minutes, for the account that started it.

## Selecting and planning

Selecting a repository or another branch saves an immutable snapshot of its latest commit, through the same intake as before. An unchanged commit reuses the earlier snapshot, which keeps its Pinecone index and does not count as an import.

**Plan task** (Ctrl+Enter) saves the task, inspects the snapshot and makes a plan. It uses one plan from the hourly limit. It runs no code and changes no files. **Queue only** saves the task without planning.

**Index repository**, below the selected repository, puts the snapshot in Pinecone so that plans can search it. Do this before planning. It runs no code. The API starts indexing under a task, so FORG uses one you already have for that snapshot, planned or not. If there is none, it first saves your description as a queued task, which you plan when indexing finishes. The index belongs to the snapshot, so all tasks with it share the index. A new commit or another branch is a new snapshot and needs its own.

## Losing access

| What happened | What FORG does |
| - | - |
| The App was uninstalled or suspended, the repository was removed from it, or the person lost access | Refuses new snapshots and tasks from that repository, and inspecting, indexing, planning, or changing code in existing ones. A running execution stops |
| The authorization was revoked, or was unused for 6 months | Deletes the tokens and asks the person to reconnect |
| The branch was deleted | Refuses new tasks from its snapshot |
| GitHub is unavailable | Refuses for now, and keeps the connection and the draft |
| The person disconnects in FORG | Deletes the tokens and asks GitHub to end the authorization. The App stays installed until it is removed on GitHub |

Existing tasks and snapshots stay, and their owner can still open them, with their plans and results, and [delete](isolation.md#deleting-a-repository) them.

## API

All routes are under `/api/v1/github` and need a signed-in member.

| Route | Purpose |
| - | - |
| `GET /status` | The stored connection. Does not contact GitHub |
| `POST /connect` | Returns the GitHub address that asks for authorization |
| `POST /callback` | Finishes it. Called by the web app's server |
| `GET /repositories?search=` | The repositories this person can use |
| `GET /installations/{installation_id}/repositories/{github_repository_id}` | One repository |
| `GET /installations/{installation_id}/repositories/{github_repository_id}/branches` | Its branches |
| `POST /repositories/select` | Saves or reuses a snapshot, and returns a FORG repository |
| `DELETE /connection` | Disconnects |

`POST /api/v1/tasks` accepts an optional `repository_id` of a FORG repository. The task and its repository are saved together or not at all. Refusals carry a code in `X-FORG-Reason`, for example `github_reconnect` or `github_access_lost`.

## Limitations

1. **There are no webhooks**, because GitHub cannot reach an API that is not public. FORG notices lost access at the next use, not at once.
2. **Snapshots stay after access is lost.** Someone who left an organization can still read what they imported before, inside FORG.
3. **Lists stop at 1,000 repositories and 500 branches.**
4. **ZIP uploads in the web app stop at 10 MB**, because Next.js cuts longer request bodies off. The API itself accepts `FORG_REPOSITORY_UPLOAD_MAX_BYTES`.
5. **Submodules and Git LFS files are not included.** GitHub's archives contain only references to them.
