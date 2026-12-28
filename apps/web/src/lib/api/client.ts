export type ApiHealth = {
  status: "ok";
  service: "forg-api";
  agent_runtime: "not_configured";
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

export type ForgTask = {
  id: string;
  description: string;
  status: TaskStatus;
  created_at: string;
  updated_at: string;
  error: string | null;
  retrieval_status?: "disabled" | "unavailable" | "no_results" | "successful" | null;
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
};

export type TaskPlanResponse = {
  task_id: string;
  status: TaskStatus;
  plan: TaskPlan;
  retrieval_status?: "disabled" | "unavailable" | "no_results" | "successful" | null;
};

const apiBaseUrl = process.env.NEXT_PUBLIC_API_URL?.replace(/\/+$/, "");

function getApiBaseUrl(): string {
  if (!apiBaseUrl) {
    throw new Error("NEXT_PUBLIC_API_URL is not configured.");
  }
  return apiBaseUrl;
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${getApiBaseUrl()}${path}`, {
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
    throw new Error(detail);
  }
  return (await response.json()) as T;
}

export async function getApiHealth(signal?: AbortSignal): Promise<ApiHealth> {
  const response = await fetch(`${getApiBaseUrl()}/api/v1/health`, {
    method: "GET",
    headers: { Accept: "application/json" },
    cache: "no-store",
    signal,
  });

  if (!response.ok) {
    throw new Error(`API health check failed with HTTP ${response.status}.`);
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

export function createTask(description: string): Promise<ForgTask> {
  return request<ForgTask>("/api/v1/tasks", {
    method: "POST",
    body: JSON.stringify({ description }),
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
