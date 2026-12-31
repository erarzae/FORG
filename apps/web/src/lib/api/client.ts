export type ApiHealth = {
  status: "ok";
  service: "forg-api";
  agent_runtime: "sprite" | "backend" | "not_configured";
  planner: "configured" | "not_configured";
};

export const TASK_STATUSES = [
  "queued",
  "analyzing",
  "planning",
  "executing",
  "testing",
  "completed",
  "failed",
  "cancelled",
] as const;

export type TaskStatus = (typeof TASK_STATUSES)[number];

export type RetrievalStatus = "disabled" | "unavailable" | "no_results" | "successful";

export type ForgTask = {
  id: string;
  description: string;
  status: TaskStatus;
  created_at: string;
  updated_at: string;
  error: string | null;
  retrieval_status?: RetrievalStatus | null;
  repository_id?: string | null;
};

export type TaskList = {
  items: ForgTask[];
  total: number;
};

export type TaskPlan = {
  summary: string;
  requirements: string[];
  repository_facts: { fact: string; evidence: string }[];
  assumptions: string[];
  files_likely_affected: {
    path: string;
    reason: string;
    basis: "task_description" | "repository_context" | "proposed_new_file";
    evidence: string;
  }[];
  implementation_steps: { order: number; action: string }[];
  potential_risks: string[];
  verification_strategy: string[];
  clarifying_questions: string[];
};

export type RepositoryInspection = {
  workspace_name: string;
  detected_languages: string[];
  frameworks: string[];
  dependency_manifests: string[];
  structure: string[];
  important_files: string[];
  inspected_source_files: { path: string; content: string }[];
  test_files: string[];
  test_commands: string[];
  file_count: number;
  /** Missing from inspections made before FORG recognised projects. */
  profile?: RepositoryProfile | null;
};

export type RetrievedSource = {
  namespace: "project-code" | "project-docs";
  source_path: string;
  start_line: number;
  end_line: number;
  score: number | null;
};

export type PlanningContext = {
  sources: RetrievedSource[];
  inspection_supplied: boolean;
  caller_context_supplied: boolean;
  /** Why Pinecone contributed nothing; missing from plans made before this was recorded. */
  retrieval_message?: string | null;
};

export type TaskPlanResponse = {
  task_id: string;
  status: TaskStatus;
  plan: TaskPlan;
  retrieval_status?: RetrievalStatus | null;
  context?: PlanningContext | null;
};

export type Repository = {
  id: string;
  display_name: string;
  source_type: "github" | "zip";
  owner: string | null;
  name: string | null;
  selected_branch: string | null;
  commit_sha: string | null;
  /** Only for repositories from the GitHub App. */
  github_installation_id?: number | null;
  github_repository_id?: number | null;
  visibility?: "public" | "private" | "internal" | null;
  /** Set once its deletion was requested. It cannot be used again. */
  deletion_requested_at?: string | null;
};

/** What the person is asked to agree to before FORG processes repository content. */
export type Consent = {
  version: number;
  text: string;
  accepted_at: string | null;
};

export type RepositoryIndex = {
  task_id: string;
  status: "running" | "partial" | "complete" | "failed";
  eligible_files: number;
  deferred_files: number;
  failed_files: number;
  chunk_counts: Record<string, number>;
  error: string | null;
  updated_at: string;
};

export type PineconeStatus = {
  enabled: boolean;
  configured: boolean;
  connected: boolean;
  index_name: string;
  index_exists: boolean | null;
  compatible: boolean | null;
  message: string;
};

export type ExecutionStatus = {
  state: "not_configured" | "ready";
  provider: string;
  message: string;
  /** Whether this account may run code for its own tasks. The backend decides each request. */
  allowed: boolean;
  /** Whether it may also run connectivity checks, which are for administrators. */
  may_check: boolean;
  /** Whether code may be changed in repositories that people connected. */
  connected_repositories: boolean;
};

export type TaskExecution = {
  id: string;
  task_id: string;
  kind: "connectivity_check" | "task_commands" | "coding";
  /** The latest thing that happened, in FORG's own words. */
  message: string | null;
  round: number;
  max_rounds: number;
  state:
    | "accepted"
    | "provisioning"
    | "preparing"
    | "running"
    | "verifying"
    | "succeeded"
    | "failed"
    | "cancelling"
    | "cancelled"
    | "cleanup_failed";
  active: boolean;
  /** Active, but nothing is working on it; requesting it again resumes it. */
  interrupted: boolean;
  command: string | null;
  sandbox_provider: string | null;
  sandbox_state:
    | "requested"
    | "creating"
    | "created"
    | "applying_policy"
    | "ready"
    | "cleanup_pending"
    | "deleting"
    | "deleted"
    | "create_failed"
    | "abandoned"
    | null;
  sandbox_code: string | null;
  requested_at: string | null;
  started_at: string | null;
  completed_at: string | null;
  exit_code: number | null;
  stdout: string | null;
  stderr: string | null;
  output_truncated: boolean | null;
  timed_out: boolean;
  duration_ms: number | null;
  error_code: string | null;
  error_message: string | null;
};

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
    /** The API's code for a problem that the interface can help with. */
    readonly reason: string | null = null,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

// Paths are relative: this app's server adds the user's access token and passes each
// request on to the API. See app/api/v1/[...path]/route.ts.
export async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, {
    ...init,
    headers: {
      Accept: "application/json",
      ...(init?.body ? { "Content-Type": "application/json" } : {}),
      ...init?.headers,
    },
    cache: "no-store",
  });

  if (!response.ok) {
    let detail = `FORG API request failed with HTTP ${response.status}.`;
    try {
      const body = (await response.json()) as { detail?: unknown };
      if (typeof body.detail === "string") detail = body.detail;
    } catch {
      // Keep the HTTP status message if the response is not JSON.
    }
    throw new ApiError(detail, response.status, response.headers.get("x-forg-reason"));
  }
  return (response.status === 204 ? undefined : await response.json()) as T;
}

export function redeemInvitation(code: string): Promise<void> {
  return request<void>("/api/v1/invitations/redeem", {
    method: "POST",
    body: JSON.stringify({ code }),
  });
}

export async function getApiHealth(signal?: AbortSignal): Promise<ApiHealth> {
  const response = await fetch("/api/v1/health", {
    method: "GET",
    headers: { Accept: "application/json" },
    cache: "no-store",
    signal,
  });

  if (!response.ok) {
    const problem = (await response.json().catch(() => null)) as { detail?: unknown } | null;
    throw new Error(
      typeof problem?.detail === "string"
        ? problem.detail
        : `API health check failed with HTTP ${response.status}.`,
    );
  }

  const body: unknown = await response.json();
  if (
    typeof body !== "object" ||
    body === null ||
    !("status" in body) ||
    body.status !== "ok" ||
    !("service" in body) ||
    body.service !== "forg-api"
  ) {
    throw new Error("API returned an unexpected health response.");
  }

  return body as ApiHealth;
}

/** Makes the backend contact Pinecone, so call it only when the user asks. */
export function getPineconeStatus(): Promise<PineconeStatus> {
  return request<PineconeStatus>("/api/v1/knowledge/connection-status");
}

export function createTask(description: string, repositoryId?: string): Promise<ForgTask> {
  return request<ForgTask>("/api/v1/tasks", {
    method: "POST",
    body: JSON.stringify({ description, ...(repositoryId ? { repository_id: repositoryId } : {}) }),
  });
}

export function listTasks(): Promise<TaskList> {
  return request<TaskList>("/api/v1/tasks?limit=100");
}

export function getTask(taskId: string, signal?: AbortSignal): Promise<ForgTask> {
  return request<ForgTask>(`/api/v1/tasks/${encodeURIComponent(taskId)}`, {
    signal,
  });
}

export function cancelTask(taskId: string): Promise<ForgTask> {
  return request<ForgTask>(
    `/api/v1/tasks/${encodeURIComponent(taskId)}/cancel`,
    { method: "POST" },
  );
}

export function deleteTask(taskId: string): Promise<{ deleted: boolean }> {
  return request<{ deleted: boolean }>(
    `/api/v1/tasks/${encodeURIComponent(taskId)}`,
    { method: "DELETE" },
  );
}

export type BulkDeleteResult = {
  deleted: string[];
  kept: { task_id: string; reason: string }[];
};

export function deleteTasks(taskIds: string[]): Promise<BulkDeleteResult> {
  return request<BulkDeleteResult>("/api/v1/tasks/bulk-delete", {
    method: "POST",
    body: JSON.stringify({ task_ids: taskIds }),
  });
}

export function clearTaskHistory(): Promise<{ deleted_count: number }> {
  return request<{ deleted_count: number }>("/api/v1/tasks", {
    method: "DELETE",
  });
}

export function startTaskPlanning(
  taskId: string,
  repositoryContext?: string,
): Promise<TaskPlanResponse> {
  return request<TaskPlanResponse>(
    `/api/v1/tasks/${encodeURIComponent(taskId)}/plan`,
    {
      method: "POST",
      body: JSON.stringify({ repository_context: repositoryContext ?? null }),
    },
  );
}

export function getTaskPlan(taskId: string): Promise<TaskPlanResponse> {
  return request<TaskPlanResponse>(
    `/api/v1/tasks/${encodeURIComponent(taskId)}/plan`,
  );
}

export function inspectTaskRepository(
  taskId: string,
): Promise<RepositoryInspection> {
  return request<RepositoryInspection>(
    `/api/v1/tasks/${encodeURIComponent(taskId)}/repository/inspect`,
    { method: "POST" },
  );
}

export function getTaskRepositoryInspection(
  taskId: string,
  signal?: AbortSignal,
): Promise<RepositoryInspection> {
  return request<RepositoryInspection>(
    `/api/v1/tasks/${encodeURIComponent(taskId)}/repository`,
    { signal },
  );
}

export function registerGitHubRepository(repository: string): Promise<Repository> {
  return request<Repository>("/api/v1/repositories/github", {
    method: "POST",
    body: JSON.stringify({ repository }),
  });
}

export function getConsent(signal?: AbortSignal): Promise<Consent> {
  return request<Consent>("/api/v1/me/consent", { signal });
}

export function giveConsent(version: number): Promise<Consent> {
  return request<Consent>("/api/v1/me/consent", {
    method: "PUT",
    body: JSON.stringify({ version }),
  });
}

export function withdrawConsent(): Promise<void> {
  return request<void>("/api/v1/me/consent", { method: "DELETE" });
}

/** Delete a repository from FORG. Its tasks go with it, but only if that is asked for. */
export function deleteRepository(
  repositoryId: string,
  includeTasks: boolean,
): Promise<{ deleted_tasks: number }> {
  return request<{ deleted_tasks: number }>(
    `/api/v1/repositories/${encodeURIComponent(repositoryId)}?include_tasks=${includeTasks}`,
    { method: "DELETE" },
  );
}

export function listRepositories(signal?: AbortSignal): Promise<{ items: Repository[] }> {
  return request<{ items: Repository[] }>("/api/v1/repositories?limit=100", { signal });
}

export function getRepository(repositoryId: string, signal?: AbortSignal): Promise<Repository> {
  return request<Repository>(
    `/api/v1/repositories/${encodeURIComponent(repositoryId)}`,
    { signal },
  );
}

export async function associateTaskRepository(
  taskId: string,
  repositoryId: string,
): Promise<void> {
  await request<unknown>(`/api/v1/tasks/${encodeURIComponent(taskId)}/repository`, {
    method: "PUT",
    body: JSON.stringify({ repository_id: repositoryId }),
  });
}

/** Start or continue indexing with one bounded batch. */
export function startRepositoryIndex(taskId: string): Promise<RepositoryIndex> {
  return request<RepositoryIndex>(
    `/api/v1/tasks/${encodeURIComponent(taskId)}/repository/index`,
    { method: "POST" },
  );
}

/** Returns null if the task's current repository has not been indexed. */
export async function getRepositoryIndex(
  taskId: string,
  signal?: AbortSignal,
): Promise<RepositoryIndex | null> {
  try {
    return await request<RepositoryIndex>(
      `/api/v1/tasks/${encodeURIComponent(taskId)}/repository/index`,
      { signal },
    );
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) return null;
    throw error;
  }
}

/** Reports the backend's configuration; it does not contact the provider. */
export function getExecutionStatus(signal?: AbortSignal): Promise<ExecutionStatus> {
  return request<ExecutionStatus>("/api/v1/execution/status", { signal });
}

/**
 * Creates a temporary remote sandbox, so call it only when the user asks. Repeating a key
 * returns the same execution instead of starting another one.
 */
export function requestConnectivityCheck(
  taskId: string,
  idempotencyKey: string,
): Promise<TaskExecution> {
  return request<TaskExecution>(
    `/api/v1/tasks/${encodeURIComponent(taskId)}/executions`,
    {
      method: "POST",
      body: JSON.stringify({ kind: "connectivity_check" }),
      headers: { "Idempotency-Key": idempotencyKey },
    },
  );
}

export type CheckKind = "syntax" | "test" | "lint" | "typecheck" | "build";

export type DetectedProject = {
  root: string;
  ecosystem: string;
  languages: string[];
  frameworks: string[];
  build_systems: string[];
  package_manager: string | null;
  manifests: string[];
  lockfiles: string[];
  entry_points: string[];
  dependencies: "none" | "present" | "missing" | "unknown";
  missing_dependencies: string[];
  problems: string[];
};

export type RepositoryProfile = {
  projects: DetectedProject[];
  /** Recognised languages for which FORG cannot run anything yet. */
  not_executable: string[];
};

export type CodingCheck = { argv: string[]; working_directory: string };

export type CodingProposal = {
  files: string[];
  excluded_files: string[];
  repository: RepositoryProfile;
  /** A check that needs missing packages cannot be chosen. */
  checks: (CodingCheck & { kind: CheckKind; needs: string[]; selected: boolean })[];
  syntax_files: string[];
};

export type CodingChoice = {
  files: string[];
  allow_deletion: boolean;
  max_repairs: number;
  check_syntax: boolean;
  checks: CodingCheck[];
};

/** Exactly what the owner approves. The digest identifies it, including the plan. */
export type CodingApproval = {
  revision: number;
  digest: string;
  permitted_files: string[];
  allow_deletion: boolean;
  max_repairs: number;
  checks: (CodingCheck & { kind: CheckKind })[];
  timeout_seconds: number;
  plan_summary: string;
  task_description: string;
  repository: string;
  branch: string | null;
  commit: string | null;
  approved_by_user_id: string | null;
  approved_at: string | null;
};

export type CodingResult = {
  outcome: "ready_for_review" | "checks_failed";
  summary: string;
  model: string;
  rounds: number;
  files: { path: string; action: "created" | "modified" | "deleted" }[];
  diff: string;
  /** What the checks can show at most. */
  verification: "none" | "syntax_only" | "partial" | "checks";
  missing_dependencies: string[];
  checks: {
    argv: string[];
    working_directory: string;
    kind: CheckKind;
    passed: boolean;
    exit_code: number | null;
    timed_out: boolean;
    duration_ms: number | null;
    stdout: string;
    stderr: string;
    output_truncated: boolean;
  }[];
  side_effects: string[];
  created_by_checks: number;
  /** What the agent did inside the Sprite, or null if the backend called the model. */
  agent?: {
    connectors: { service: "model" | "github"; state: string }[];
    steps: { action: string; path: string | null; ok: boolean }[];
    model_calls: number;
    github_calls: number;
    // Missing in results that are older than these fields.
    model_tokens?: number;
    later_version_failed?: boolean;
    /** Expectations that an earlier version of the tests held and this one does not. */
    dropped_tests?: string[];
    cases?: {
      requirement: number;
      kind: "valid" | "malformed" | "boundary" | "wrong_type" | "other";
      case: string;
      /** FORG found the test that the agent named. It does not show that it is a good one. */
      tested: boolean;
    }[];
  } | null;
  /** Who wrote the tests that ran. Also missing in older results. */
  test_author?: "agent" | "repository" | null;
  untested_requirements?: string[];
};

export type CodingDetail = {
  execution: TaskExecution;
  approval: CodingApproval | null;
  result: CodingResult | null;
};

function codingPath(taskId: string, rest: string): string {
  return `/api/v1/tasks/${encodeURIComponent(taskId)}/${rest}`;
}

/** The task's newest code changes, or null if there have been none. */
export async function getCoding(
  taskId: string,
  signal?: AbortSignal,
): Promise<CodingDetail | null> {
  try {
    return await request<CodingDetail>(codingPath(taskId, "coding"), { signal });
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) return null;
    throw error;
  }
}

export function getCodingProposal(taskId: string): Promise<CodingProposal> {
  return request<CodingProposal>(codingPath(taskId, "coding/proposal"));
}

/** Stores what would be approved and returns it for review. Nothing runs. */
export function submitCodingSpecification(
  taskId: string,
  choice: CodingChoice,
): Promise<CodingApproval> {
  return request<CodingApproval>(codingPath(taskId, "coding/specification"), {
    method: "POST",
    body: JSON.stringify(choice),
  });
}

/** Approves exactly this digest and starts one billable execution of it. */
export function approveCoding(
  taskId: string,
  digest: string,
  idempotencyKey: string,
): Promise<TaskExecution> {
  return request<TaskExecution>(codingPath(taskId, "executions"), {
    method: "POST",
    body: JSON.stringify({ kind: "coding", approved_digest: digest }),
    headers: { "Idempotency-Key": idempotencyKey },
  });
}

export function cancelExecution(taskId: string, executionId: string): Promise<TaskExecution> {
  return request<TaskExecution>(
    codingPath(taskId, `executions/${encodeURIComponent(executionId)}/cancel`),
    { method: "POST" },
  );
}

/** Returns null if the task has never had an execution. */
export async function getLatestExecution(
  taskId: string,
  signal?: AbortSignal,
): Promise<TaskExecution | null> {
  try {
    return await request<TaskExecution>(
      `/api/v1/tasks/${encodeURIComponent(taskId)}/executions/latest`,
      { signal },
    );
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) return null;
    throw error;
  }
}
