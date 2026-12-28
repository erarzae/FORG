# FORG

FORG is an autonomous software engineering agent in development. This repository contains the initial product foundation: a Next.js interface and a FastAPI service boundary. It does **not** yet execute coding tasks, access private GitHub repositories, or provision Fly.io Sprites.

## Requirements

- Node.js 20+
- npm 10+
- Python 3.11+

## Local setup

1. Copy `.env.example` to `.env` and adjust values if needed. For Next.js, also put `NEXT_PUBLIC_API_URL=http://127.0.0.1:8000` in `apps/web/.env.local` (Next.js loads environment files from the web app directory).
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

The web app is available at http://localhost:3000. The API health endpoint is http://localhost:8000/api/v1/health, and interactive API documentation is at http://localhost:8000/docs.

## Agent task foundation

Coding task requests are stored in local SQLite at `apps/api/data/forg.db` by default. Override the location with `FORG_DATABASE_PATH` (relative paths are resolved from the API working directory). Tasks remain in planning after a generated plan; code execution is not configured.

Task API:

- `POST /api/v1/tasks` — submit `{ "description": "..." }`
- `GET /api/v1/tasks` — list persisted tasks (`limit` and `offset` supported)
- `GET /api/v1/tasks/{task_id}` — retrieve a task
- `POST /api/v1/tasks/{task_id}/cancel` — cancel a non-terminal task
- `POST /api/v1/tasks/{task_id}/plan` — plan a queued task; optionally pass `repository_context`
- `GET /api/v1/tasks/{task_id}/plan` — retrieve the stored structured plan
- `POST /api/v1/tasks/{task_id}/repository/inspect` — inspect the backend-configured workspace read-only and attach the result to the task
- `GET /api/v1/tasks/{task_id}/repository` — retrieve that task's stored inspection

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

The web dashboard requests `GET ${NEXT_PUBLIC_API_URL}/api/v1/health` on load and every 15 seconds. Local CORS allows the web origin configured by `FORG_WEB_ORIGIN` (default `http://localhost:3000`).

### AI planning provider

Gemini is the active provider by default. Set `AI_PROVIDER=gemini`, `GEMINI_API_KEY`, and optionally `GEMINI_MODEL` in the backend root `.env`. The default model is `gemini-3.5-flash-lite`. Install the API dependency with `pip install -e .` from `apps/api`, then restart FastAPI after changing provider settings.

OpenAI remains available as an alternative: set `AI_PROVIDER=openai`, `OPENAI_API_KEY`, and optionally `OPENAI_MODEL` (default `gpt-4.1-mini`). FORG selects exactly the configured provider; it does not fall back to the other provider when credentials or requests fail.

Keep all provider keys only in the backend `.env` or process environment—never in `apps/web/.env.local` or a `NEXT_PUBLIC_*` variable. Planning requests treat task text and supplied repository context as untrusted data and return the existing structured plan only. They do not edit files, execute commands, or claim verification.

The SQLite task initializer adds a nullable `plan_json` column to existing databases when absent, preserving previously stored task records.

### Repository inspection (Milestone 4A)

Repository inspection is a separate read-only service behind a narrow workspace interface. For local development, set `FORG_WORKSPACE_ROOT` in the backend environment to one trusted workspace directory and restart the API. The public API accepts no filesystem path; it can inspect only that configured root. Leave it unset to disable inspection. A future Sprite workspace can implement the same interface without exposing the host filesystem.

Inspection summarizes languages, frameworks, manifests, structure, key files and likely test commands, and includes a bounded selection of sanitized source context for planning. It never executes scripts or writes repository files. It excludes environment/credential files, private keys, symlinks, generated/dependency directories, binary files, and oversized files. Planner requests automatically use a task's saved inspection unless an explicit `repository_context` is supplied.

### Repository intake (Stage 2)

Repositories can be registered from public GitHub or ZIP archives. GitHub intake accepts `owner/repository` or an HTTPS `github.com` repository URL, resolves the selected branch to a commit SHA, and stores an immutable archive snapshot. Private repositories are not supported because FORG has no authenticated user or safe per-user GitHub credential flow.

- `POST /api/v1/repositories/github` — register `{ "repository": "owner/name", "branch": "main" }`; branch is optional.
- `POST /api/v1/repositories/zip?filename=source.zip` — send the raw ZIP bytes with `Content-Type: application/zip`; optional `display_name` query parameter.
- `GET /api/v1/repositories` and `GET /api/v1/repositories/{repository_id}` — list and retrieve validated repository metadata; internal storage references are not returned.
- `PUT /api/v1/tasks/{task_id}/repository` — associate `{ "repository_id": "..." }` with a task. The exact repository ID, snapshot digest, and commit reference are stored with the task and copied to future execution records. Association may change only while the task is queued and unplanned. It cannot change after planning begins or after an execution run exists; replanning is required if the desired repository differs from the one present at planning time.

**Production deployment blocker:** repository intake and association endpoints have no authentication or per-user ownership/authorization checks. CORS does not provide authorization. Do not expose these APIs to an untrusted public deployment until authentication and repository ownership enforcement are implemented. At minimum, future authentication work must identify every caller on all repository, task, execution, inspection, and indexing endpoints; enforce per-user ownership/authorization for repository registration, listing, metadata reads, task association, and snapshot consumers; define an authenticated GitHub access model before private repositories are supported; and add audit logging, CSRF/rate-limit protections as appropriate. GitHub intake remains public-repository-only and sends no credentials.

Snapshots are stored under the server-controlled `FORG_REPOSITORY_STORAGE_ROOT` (default `~/.forg/repository-snapshots`), separate from the configured inspection workspace and application source. Registered snapshots are promoted atomically, same-ID replacement is rejected, and files/directories are set read-only as defense in depth. The snapshot digest covers every directory path (including empty directories) and every file's relative path plus content hash, independent of archive order; filesystem modes are intentionally excluded because they vary across platforms and are not snapshot identity. Consumers must retrieve and delete snapshots with the expected digest; the storage layer verifies the full tree before returning a path or deleting it. Filesystem permissions are not treated as the security boundary. SQLite schema version 7 preserves existing repository, task, execution-run, queue, and indexing records while adding triggers that validate task/execution repository snapshot associations and make them immutable at the database boundary.

Upload size, extracted size, file count, compression ratio, aggregate committed storage, aggregate snapshot count, aggregate staging bytes, central-directory size, and concurrent intake can be limited with `FORG_REPOSITORY_UPLOAD_MAX_BYTES`, `FORG_REPOSITORY_EXTRACTED_MAX_BYTES`, `FORG_REPOSITORY_MAX_FILES`, `FORG_REPOSITORY_MAX_COMPRESSION_RATIO`, `FORG_REPOSITORY_STORAGE_MAX_BYTES`, `FORG_REPOSITORY_STORAGE_MAX_SNAPSHOTS`, `FORG_REPOSITORY_STAGING_MAX_BYTES`, `FORG_REPOSITORY_MAX_CENTRAL_DIRECTORY_BYTES`, and `FORG_REPOSITORY_INTAKE_MAX_CONCURRENT`. ZIP upload admission is reserved before request-body streaming/spooling, so a busy intake rejects new uploads before buffering them. A bounded ZIP preflight reads the EOCD/Zip64 records and central-directory bounds before the standard library parses entries. ZIP symlinks, special entries, encrypted entries, duplicate or case-conflicting paths, malformed local/central header metadata, resource-limit violations, and path traversal are rejected. Intake does not execute repository content, and attaching a repository does not start execution.

Stale staging directories and orphaned lock files older than `FORG_REPOSITORY_STALE_ARTIFACT_SECONDS` are recovered at storage startup only when an OS advisory lock confirms no active intake owns them. This recovery relies on working advisory file locks (local filesystems). The storage quota, admission, snapshot-count, staging, and recovery guarantees are single-process safeguards, not a distributed lock or atomic cross-process quota. For local single-process development, the defaults are sufficient and stale artifacts can be left to startup recovery. For a public or multi-worker deployment, complete the authentication/ownership work above, use a single writer for repository storage or an external transactional coordinator/lock service, place storage on a filesystem with reliable locking, and monitor disk usage; automatic snapshot retention, garbage collection, and deletion of unreferenced snapshots are not implemented. Uploads are spooled after a small in-memory threshold while enforcing the per-request byte cap.

To request a real Gemini plan locally, set `GEMINI_API_KEY` in the root `.env` and ensure `AI_PROVIDER=gemini`, restart FastAPI, submit a task in the dashboard, then select **Generate plan**. The task must be queued. On success it remains in `planning`, and the stored result can be retrieved from `GET /api/v1/tasks/{task_id}/plan`. Without valid selected-provider configuration, the task is marked failed and the API returns a clear provider error; no mock plan is returned.

### Optional Pinecone knowledge layer (Milestone 4B)

Pinecone is a separate, disabled-by-default persistence integration; it does not change provider selection, planning, or repository inspection. Set `PINECONE_ENABLED=true` and `PINECONE_API_KEY` in the backend environment to enable status checks. `PINECONE_INDEX_NAME` defaults to `forg-knowledge`; `PINECONE_CLOUD` and `PINECONE_REGION` are required only when creating a missing index. FORG uses the Pinecone Python SDK Documents API schema with `text-embedding-3-small` (1,536 dimensions, global processing location for Starter plan compatibility) and full-text search on `content`. Document writes and embedded search use Pinecone's matching model configuration and `truncate=END`.

`GET /api/v1/knowledge/connection-status` and `GET /api/v1/knowledge/index-status` return safe status only; they do not create or mutate an index. Index provisioning is exposed to backend code via the isolated knowledge service: it creates only when the index is absent, reuses a compatible index, and fails without modifying an incompatible one. The service defines isolated `project-code`, `project-docs`, `project-memory`, and `global-memory` namespaces/categories and metadata validation. Global memory rejects source paths to avoid placing private project source there. Pinecone documents: [text-embedding-3-small](https://docs.pinecone.io/models/text-embedding-3-small). No indexing API or planner retrieval is enabled in this milestone.

### Repository indexing (Milestone 4C)

Repository indexing is a task-scoped, read-only pipeline separate from planning and AI providers. First call `POST /api/v1/tasks/{task_id}/repository/inspect`, then start or resume one bounded batch with `POST /api/v1/tasks/{task_id}/repository/index` (returns `202`) and poll `GET /api/v1/tasks/{task_id}/repository/index`. Repeat the POST while status is `partial`; each request rescans and reconciles the safe candidate manifest, then processes the next bounded batch. Completion is reported only after all eligible candidates succeed and a complete scan permits stale-record cleanup. Status includes discovered/eligible/indexed/skipped/deferred/updated/deleted/failed file counts, chunk counts by namespace, `status` (`running`, `partial`, `complete`, or `failed`), and a safe error message. These endpoints follow the existing task API access model and require an unguessable task UUID; FORG does not yet provide user authentication, so deployments needing user-level access control should put the API behind an authenticated gateway.

The indexer uses the already configured `FORG_WORKSPACE_ROOT` through the same `LocalReadOnlyWorkspace` path validation, ignored directories, secret-file exclusions, UTF-8/binary checks, 128 KB per-file bound, and 5,000-entry traversal bound as inspection. Each request processes no more than inspection's 24-file and 36 KB total-source bounds; excess files remain in a durable SQLite queue for later batches, and individually over-budget or unreadable files remain failed rather than being counted as indexed. It indexes supported source-language extensions plus Markdown, MDX, reStructuredText, and text documentation. Source is redacted with the inspection secret scrubber before any provider call. It does not execute code or write repository files; SQLite/database files, environment files, credentials, private keys, sensitive `secrets`/`credentials`/`private`/`keys` directories at any depth, symlinks, dependencies, generated `*.egg-info`/`*.dist-info` metadata, and build/runtime directories are not indexed.

Files are split into lossless, line-aware chunks (target maximum 4,000 characters). Stable chunk IDs derive from project/repository identity, category, path, and chunk ordinal. The SQLite indexing manifest stores file hashes and known chunk IDs, not source contents. Unchanged hashes are skipped; changed files are upserted before stale chunk IDs are deleted; deleted files are cleaned up only after a complete, failure-free workspace scan. Provider operations and SQLite commits cannot form a distributed transaction; deterministic IDs, retained manifests, and retryable known-ID deletions make interruption recovery idempotent. A database-backed lease is claimed atomically; active workers renew it, and a worker whose lease expires is fenced from further manifest/queue writes. A crashed worker becomes reclaimable after its lease expires. SQLite migration version 2 atomically rebuilds older queue tables whose state constraint lacks `updated`; queue rows and indexing manifests are retained, and initialization is safe to rerun. Existing saved inspections without a valid 32-character lowercase hexadecimal repository ID are rejected; inspect the configured repository again to create a current identity-bound inspection. Project source and docs are written only to `project-code` and `project-docs`; no indexing writes to `project-memory` or `global-memory`. No repository indexing occurs until the task-scoped POST endpoint is called.

### Sandbox foundation (Stage 3, M0)

`forg_api.execution.sandbox` defines the provider-independent sandbox contract, typed models, errors, and a factory. It is disabled by default (`FORG_SANDBOX_ENABLED=false`) and exposes no API route. When enabled, `FORG_SANDBOX_PROVIDER=sprites` requires `SPRITES_TOKEN`, a backend-only Sprites organization token; `FLY_API_TOKEN` is not used for sandboxes. Unsupported providers fail with a configuration error and FORG never falls back to another provider. Sprites operations are placeholders that fail explicitly: no HTTP client, sandbox creation, or command execution exists yet.

## Current scope

FORG can create and persist structured plans using the selected Gemini or OpenAI provider and accept validated public GitHub/ZIP repository snapshots. Code execution, shell commands, Fly.io integration, and deployment are not implemented.
