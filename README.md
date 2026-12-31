# FORG

FORG is an autonomous software engineering agent in development. This repository contains the initial product foundation: a Next.js interface and a FastAPI service boundary. People [sign in](docs/authentication.md) with GitHub through WorkOS AuthKit, and anyone can [register](docs/accounts.md). They can connect a [GitHub App](docs/github-app.md) to plan tasks for their own public and private repositories. FORG does **not** yet execute coding tasks. Its only remote execution is an optional [connectivity check](docs/connectivity-check.md), which is off by default.

## Requirements

- Node.js 22.11+
- npm 10+
- Python 3.11+

## Local setup

1. Copy `.env.example` to `.env` and adjust values if needed. For Next.js, also put `NEXT_PUBLIC_API_URL=http://127.0.0.1:8000` in `apps/web/.env.local` (Next.js loads environment files from the web app directory). Sign-in needs more settings in both files; see [Authentication](docs/authentication.md).
2. Install frontend dependencies:

   ```bash
   npm install
   ```

3. Start the web app:

   ```bash
   npm run dev:web
   ```

4. In another terminal, create and activate a Python virtual environment, then install and run the API:

   ```bash
   cd apps/api
   python -m venv .venv
   # Windows PowerShell:
   .venv\Scripts\Activate.ps1
   # macOS/Linux:
   # source .venv/bin/activate
   pip install -e .
   uvicorn forg_api.main:app --reload --host 127.0.0.1 --port 8000
   ```

The web app is available at http://localhost:3000. Every API route, including `/api/v1/health`, needs a signed-in user with access to FORG. Interactive API documentation is at http://localhost:8000/docs.

## Agent task foundation

Coding task requests are stored in local SQLite at `apps/api/data/forg.db` by default. Override the location with `FORG_DATABASE_PATH` (relative paths are resolved from the API working directory). Tasks remain in planning after a generated plan; code execution is not configured.

Task API:

- `POST /api/v1/tasks` — submit `{ "description": "..." }`
- `GET /api/v1/tasks` — list persisted tasks (`limit` and `offset` supported)
- `GET /api/v1/tasks/{task_id}` — retrieve a task
- `POST /api/v1/tasks/{task_id}/cancel` — cancel a non-terminal task
- `DELETE /api/v1/tasks/{task_id}` — delete one task (`404` if unknown, `409` with the reason while it is being planned, indexed, or executed)
- `POST /api/v1/tasks/bulk-delete` — delete up to 100 tasks, `{ "task_ids": ["..."] }`; returns the `deleted` IDs and each `kept` task with its reason
- `DELETE /api/v1/tasks` — delete all finished tasks
- `POST /api/v1/tasks/{task_id}/plan` — plan a queued task; optionally pass `repository_context`
- `GET /api/v1/tasks/{task_id}/plan` — retrieve the stored structured plan, its retrieval status, and the context the planner received
- `POST /api/v1/tasks/{task_id}/repository/inspect` — inspect the task's repository read-only and save the result with the task
- `GET /api/v1/tasks/{task_id}/repository` — retrieve the stored inspection of the task's current repository

Deleting a task also deletes its plan, inspection, index-run status, execution specifications, and finished executions. Repositories, snapshots, indexed content, and the sandbox ledger are kept.

Run backend tests from `apps/api` after installing test extras:

```bash
pip install -e ".[test]"
pytest
```

## Architecture

- `apps/web`: App Router frontend and reusable UI components.
- `apps/api`: FastAPI service with versioned routes, settings, and domain boundaries.
- `packages`: reserved for shared contracts and tooling as the product develops.

The API separates orchestration, execution environments, and integrations. Future Sprite and GitHub adapters should be introduced behind these boundaries; no provider credentials or live operations are assumed by this foundation.

## Configuration

Configuration is read from environment variables. The API uses the `FORG_` prefix for application settings. Never commit real secrets; `.env` is ignored by Git.

The web dashboard checks `/api/v1/health` on load and every 15 seconds. The browser sends API requests to the web app, whose server adds the user's access token and passes them to `NEXT_PUBLIC_API_URL`. Local CORS allows the web origin configured by `FORG_WEB_ORIGIN` (default `http://localhost:3000`).

### AI planning provider

Gemini is the active provider by default. Set `AI_PROVIDER=gemini`, `GEMINI_API_KEY`, and optionally `GEMINI_MODEL` in the backend root `.env`. The default model is `gemini-3.5-flash-lite`. Its thinking, time limits, and retries can be configured too; [Gemini for private repositories](docs/gemini.md) explains them and the paid setup. Install the API dependency with `pip install -e .` from `apps/api`, then restart FastAPI after changing provider settings.

OpenAI remains available as an alternative: set `AI_PROVIDER=openai`, `OPENAI_API_KEY`, and optionally `OPENAI_MODEL` (default `gpt-4.1-mini`). FORG selects exactly the configured provider; it does not fall back to the other provider when credentials or requests fail.

Keep all provider keys only in the backend `.env` or process environment—never in `apps/web/.env.local` or a `NEXT_PUBLIC_*` variable. Planning requests treat task text and supplied repository context as untrusted data and return the existing structured plan only. They do not edit files, execute commands, or claim verification.

The SQLite task initializer adds a nullable `plan_json` column to existing databases when absent, preserving previously stored task records.

### Repository inspection (Milestone 4A)

Repository inspection is a separate read-only service behind a narrow workspace interface. For local development, set `FORG_WORKSPACE_ROOT` in the backend environment to one trusted workspace directory and restart the API. The public API accepts no filesystem path. A task with an attached repository uses that repository's verified snapshot instead; the configured root is only for tasks without one. Leave it unset to disable inspection for those tasks. A future Sprite workspace can implement the same interface without exposing the host filesystem.

Inspection summarizes languages, frameworks, manifests, structure, key files and likely test commands, and includes a bounded selection of sanitized source context for planning. It never executes scripts or writes repository files. It excludes environment/credential files, private keys, symlinks, generated/dependency directories, binary files, and oversized files. Planner requests automatically use a task's saved inspection unless an explicit `repository_context` is supplied.

### Repository intake (Stage 2)

Repositories can be registered from public GitHub or ZIP archives. GitHub intake accepts `owner/repository` or an HTTPS `github.com` repository URL, resolves the selected branch to a commit SHA, and stores an immutable archive snapshot. This route reads only public repositories; private ones come through the [GitHub App](docs/github-app.md).

- `POST /api/v1/repositories/github` — register `{ "repository": "owner/name", "branch": "main" }`; branch is optional.
- `POST /api/v1/repositories/zip?filename=source.zip` — send the raw ZIP bytes with `Content-Type: application/zip`; optional `display_name` query parameter.
- `GET /api/v1/repositories` and `GET /api/v1/repositories/{repository_id}` — list and retrieve validated repository metadata; internal storage references are not returned.
- `PUT /api/v1/tasks/{task_id}/repository` — associate `{ "repository_id": "..." }` with a task. The exact repository ID, snapshot digest, and commit reference are stored with the task and copied to future execution records. Association may change only while the task is queued and unplanned. It cannot change after planning begins or after an execution run exists; replanning is required if the desired repository differs from the one present at planning time.

Every task and repository belongs to one account; see [accounts and limits](docs/accounts.md). FORG has not been reviewed for a public deployment, so keep the API private.

Snapshots are stored under the server-controlled `FORG_REPOSITORY_STORAGE_ROOT` (default `~/.forg/repository-snapshots`), separate from the configured inspection workspace and application source. Registered snapshots are promoted atomically, same-ID replacement is rejected, and files/directories are set read-only as defense in depth. The snapshot digest covers every directory path (including empty directories) and every file's relative path plus content hash, independent of archive order; filesystem modes are intentionally excluded because they vary across platforms and are not snapshot identity. Consumers must retrieve and delete snapshots with the expected digest; the storage layer verifies the full tree before returning a path or deleting it. Filesystem permissions are not treated as the security boundary. SQLite schema version 7 preserves existing repository, task, execution-run, queue, and indexing records while adding triggers that validate task/execution repository snapshot associations and make them immutable at the database boundary.

Upload size, extracted size, file count, compression ratio, aggregate committed storage, aggregate snapshot count, aggregate staging bytes, central-directory size, and concurrent intake can be limited with `FORG_REPOSITORY_UPLOAD_MAX_BYTES`, `FORG_REPOSITORY_EXTRACTED_MAX_BYTES`, `FORG_REPOSITORY_MAX_FILES`, `FORG_REPOSITORY_MAX_COMPRESSION_RATIO`, `FORG_REPOSITORY_STORAGE_MAX_BYTES`, `FORG_REPOSITORY_STORAGE_MAX_SNAPSHOTS`, `FORG_REPOSITORY_STAGING_MAX_BYTES`, `FORG_REPOSITORY_MAX_CENTRAL_DIRECTORY_BYTES`, and `FORG_REPOSITORY_INTAKE_MAX_CONCURRENT`. ZIP upload admission is reserved before request-body streaming/spooling, so a busy intake rejects new uploads before buffering them. A bounded ZIP preflight reads the EOCD/Zip64 records and central-directory bounds before the standard library parses entries. ZIP symlinks, special entries, encrypted entries, duplicate or case-conflicting paths, malformed local/central header metadata, resource-limit violations, and path traversal are rejected. Intake does not execute repository content, and attaching a repository does not start execution.

Stale staging directories and orphaned lock files older than `FORG_REPOSITORY_STALE_ARTIFACT_SECONDS` are recovered at storage startup only when an OS advisory lock confirms no active intake owns them. This recovery relies on working advisory file locks (local filesystems). The storage quota, admission, snapshot-count, staging, and recovery guarantees are single-process safeguards, not a distributed lock or atomic cross-process quota. For local single-process development, the defaults are sufficient and stale artifacts can be left to startup recovery. For a public or multi-worker deployment, complete the authentication/ownership work above, use a single writer for repository storage or an external transactional coordinator/lock service, place storage on a filesystem with reliable locking, and monitor disk usage; automatic snapshot retention, garbage collection, and deletion of unreferenced snapshots are not implemented. Uploads are spooled after a small in-memory threshold while enforcing the per-request byte cap.

To request a real Gemini plan locally, set `GEMINI_API_KEY` in the root `.env` and ensure `AI_PROVIDER=gemini`, restart FastAPI, submit a task in the dashboard, then select **Generate plan**. The task must be queued. On success it remains in `planning`, and the stored result can be retrieved from `GET /api/v1/tasks/{task_id}/plan`. Without valid selected-provider configuration, the task is marked failed and the API returns a clear provider error; no mock plan is returned.

### Optional Pinecone knowledge layer (Milestone 4B)

Pinecone is a separate, disabled-by-default persistence integration; it does not change provider selection, planning, or repository inspection. Set `PINECONE_ENABLED=true` and `PINECONE_API_KEY` in the backend environment to enable status checks. `PINECONE_INDEX_NAME` defaults to `forg-knowledge`; `PINECONE_CLOUD` and `PINECONE_REGION` are required only when creating a missing index. FORG uses the Pinecone Python SDK Documents API schema with `text-embedding-3-small` (1,536 dimensions, global processing location for Starter plan compatibility) and full-text search on `content`. Document writes and embedded search use Pinecone's matching model configuration and `truncate=END`.

`GET /api/v1/knowledge/connection-status` and `GET /api/v1/knowledge/index-status` return safe status only; they do not create or mutate an index. Index provisioning is exposed to backend code via the isolated knowledge service: it creates only when the index is absent, reuses a compatible index, and fails without modifying an incompatible one. The service defines isolated `project-code`, `project-docs`, `project-memory`, and `global-memory` namespaces/categories and metadata validation. Global memory rejects source paths to avoid placing private project source there. Pinecone documents: [text-embedding-3-small](https://docs.pinecone.io/models/text-embedding-3-small). No indexing API or planner retrieval is enabled in this milestone.

### Repository indexing (Milestone 4C)

Repository indexing is a task-scoped, read-only pipeline separate from planning and AI providers. First call `POST /api/v1/tasks/{task_id}/repository/inspect`, then start or resume one bounded batch with `POST /api/v1/tasks/{task_id}/repository/index` (returns `202`) and poll `GET /api/v1/tasks/{task_id}/repository/index`. Repeat the POST while status is `partial`; each request rescans and reconciles the safe candidate manifest, then processes the next bounded batch. Completion is reported only after all eligible candidates succeed and a complete scan permits stale-record cleanup. Status includes discovered/eligible/indexed/skipped/deferred/updated/deleted/failed file counts, chunk counts by namespace, `status` (`running`, `partial`, `complete`, or `failed`), and a safe error message. Only the owner of the task can use these endpoints.

Inspection, indexing, and retrieval use the snapshot attached to the task, or `FORG_WORKSPACE_ROOT` if the task has no repository. The snapshot's digest is verified each time; if it is missing or changed, the request fails with `409` and never falls back to the configured root. Index records are keyed by repository and snapshot together, so repositories never share them.

The indexer reads through the same `LocalReadOnlyWorkspace` path validation, ignored directories, secret-file exclusions, UTF-8/binary checks, 128 KB per-file bound, and traversal bound as inspection (5,000 entries for the configured root, the intake limits for a snapshot). Each request processes no more than inspection's 24-file and 36 KB total-source bounds; excess files remain in a durable SQLite queue for later batches, a file larger than 36 KB (but within the 128 KB per-file bound) gets a batch of its own, and unreadable files remain failed rather than being counted as indexed. It indexes supported source-language extensions plus Markdown, MDX, reStructuredText, and text documentation. Source is redacted with the inspection secret scrubber before any provider call. It does not execute code or write repository files; SQLite/database files, environment files, credentials, private keys, sensitive `secrets`/`credentials`/`private`/`keys` directories at any depth, symlinks, dependencies, generated `*.egg-info`/`*.dist-info` metadata, and build/runtime directories are not indexed.

Files are split into lossless, line-aware chunks (target maximum 4,000 characters). Stable chunk IDs derive from project/repository identity, category, path, and chunk ordinal. The SQLite indexing manifest stores file hashes and known chunk IDs, not source contents. Unchanged hashes are skipped; changed files are upserted before stale chunk IDs are deleted; deleted files are cleaned up only after a complete, failure-free workspace scan. Provider operations and SQLite commits cannot form a distributed transaction; deterministic IDs, retained manifests, and retryable known-ID deletions make interruption recovery idempotent. A database-backed lease is claimed atomically; active workers renew it, and a worker whose lease expires is fenced from further manifest/queue writes. A crashed worker becomes reclaimable after its lease expires. SQLite migration version 2 atomically rebuilds older queue tables whose state constraint lacks `updated`; queue rows and indexing manifests are retained, and initialization is safe to rerun. Existing saved inspections without a valid 32-character lowercase hexadecimal repository ID are rejected; inspect the repository again to create a current identity-bound inspection. Project source and docs are written only to the `project-code` and `project-docs` namespaces [of the task's owner](docs/isolation.md#the-search-index); no indexing writes to `project-memory` or `global-memory`. No repository indexing occurs until the task-scoped POST endpoint is called.

**Dashboard.** **Index repository** is below the repository selected for a new task, and in the details of any task with a repository. It repeats the bounded batches until indexing completes or fails. For a queued task, the dashboard can also attach a public GitHub repository by URL (or one added before). Leaving the page, or both the task and the selected repository, stops after the current batch; **Continue indexing** resumes it. Each plan shows whether Pinecone found evidence, the file, lines, namespace and score of every excerpt given to the planner, and any other context it received. These references are stored in `tasks.planning_context_json` (schema version 11), without file contents. "No matching evidence" and "Retrieval failed" are separate results, and neither credits Pinecone; both show the reason, never the provider's own text. The API log names the error type and HTTP status.

**Windows and WSL.** `FORG_WORKSPACE_ROOT` may be a Windows path such as `C:/project` even if the API runs in WSL, where it is opened as `/mnt/c/project`. The directory has the same repository identity either way, so an index built from one is found from the other. This assumes WSL's default `/mnt` mount location.

### Sandbox providers and ledger (Stage 3, M0–M2.1)

`forg_api.execution.sandbox` defines a provider-independent contract, typed models and errors, and a factory. It is disabled by default (`FORG_SANDBOX_ENABLED=false`), and nothing starts it automatically. Through the API, administrators can request the [connectivity check](docs/connectivity-check.md), and developers [coding executions](docs/coding-execution.md) of their own tasks. Unsupported or misconfigured providers fail with a clear error; FORG never falls back to another provider.

- `FORG_SANDBOX_PROVIDER=sprites` uses the Sprites 2 HTTP API (`Sprites-Api-Version: 2026-12-01`). It also requires `SPRITES_ENABLED=true`, a separate kill switch, and `SPRITES_TOKEN`, a backend-only Sprites organization token; `FLY_API_TOKEN` is not used. Enabling it allows backend code to create billable resources.
- `FORG_SANDBOX_PROVIDER=fake` is an in-memory provider for tests and development. It runs nothing, and is refused unless `FORG_ENVIRONMENT` is `development` or `test`.

Commands are argument lists limited to 600 seconds. Non-zero exits and command timeouts are results; other failures raise a `SandboxError`. Requests are never retried, and `outcome_unknown` marks failures where the operation may still have taken effect. Sprites 2 runs only in `iad` and accepts no region, so `FORG_SPRITES_REGION` rejects any other value when the provider is selected. `SPRITES_API_BASE_URL` and `SPRITES_API_VERSION` replace the older `FORG_SPRITES_API_*` names, which still work.

**Unknown creation outcomes.** Creating a Sprite can take minutes for a new image, but the client waits only `FORG_SPRITES_REQUEST_TIMEOUT_SECONDS` (30 by default). The API documents no idempotency key and does not say that a client timeout cancels creation, so a timed-out or interrupted create may still produce a billable Sprite. Before sending another create, look up the intended Sprite name. A "not found" answer straight after a timeout is not final, because creation may still be in progress, and an `already_exists` conflict does not prove that FORG created the Sprite. The ledger below records the unknown outcome and queues that exact name for deletion.

**Provisioning and outbound network access.** `SandboxProvisioningService` creates each Sprite stopped (`start: false`), applies a deny-all [egress policy](https://docs.fly.io/sprites/sprites-2/egress-policies), reads it back, and marks the sandbox `ready` only if it matches exactly. The ledger refuses commands before that, and any failure queues the sandbox for deletion. Calling `provider.create` alone applies no policy, so a Sprite created that way has unrestricted access once it starts. The [probe](docs/coding-execution.md#checking-the-assumptions-on-a-real-sprite) confirmed on a real Sprite that outbound connections fail.

**Ledger and cleanup.** `forg_api.storage.sandbox_repository.SandboxLedger` records every intended sandbox, its commands, its deletion attempts, and an append-only event history in SQLite. Records survive task deletion and never contain tokens, argument values, environment values, output, or provider messages. Nothing provisions a sandbox automatically. The API deletes due ones by itself, at startup and every 30 seconds. From `apps/api`, an operator can use:

```bash
python -m forg_api.execution.sandbox.cleanup list          # local database only
python -m forg_api.execution.sandbox.cleanup run           # deletes due sandboxes
python -m forg_api.execution.sandbox.cleanup resolve <id>  # after checking by hand
```

`run` calls the provider, so for Sprites it is refused unless `FORG_SANDBOX_ENABLED` and `SPRITES_ENABLED` are both `true`. Set them for that one process instead of changing `.env`. See [the sandbox lifecycle](docs/sandbox-lifecycle.md) for the required order of steps and how failures are handled.

### Execution specifications

A task's plan is text and is never turned into commands. The commands FORG may one day run for a task are written as a separate, versioned [execution specification](docs/execution-specification.md): argument lists for a small set of supported tools, with limits and at least one required verification. FORG computes its digest, and an operator must approve that exact content from a terminal on the backend. Any change needs a new approval, and an approval can be revoked. The operator's identity is recorded as stated; it is not authenticated. The [lifecycle worker](docs/lifecycle-worker.md) can run an approved specification in a sandbox, after [placing the task's repository snapshot](docs/repository-transfer.md) there, checking the approval before every command, but nothing starts it and it is refused while sandboxes are disabled. Tasks cannot be completed.

### Coding executions

A developer can let FORG [change the code](docs/coding-execution.md) of a planned task: approve the files and checks, follow or stop the run, and review the diff and the check results. The coding agent [runs inside the Sprite](docs/sprite-agent.md) and calls its model through a Sprites connector. The changes stay in FORG. This is switched off for connected repositories (`FORG_CODING_ON_CONNECTED_REPOSITORIES`) and tested only on synthetic ones. [Authorization and isolation](docs/isolation.md) describes who may start it and what keeps developers apart.

## Current scope

FORG can create and persist structured plans using the selected Gemini or OpenAI provider and accept validated public GitHub/ZIP repository snapshots. It recognises JavaScript, TypeScript, and Python projects and can edit a snapshot and run its checks in a temporary sandbox, so far only for its own synthetic test repositories. Installing packages, sending changes to GitHub, and deployment are not implemented.
