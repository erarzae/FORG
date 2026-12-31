import { request, type Repository } from "@/lib/api/client";

export type GitHubStatus = {
  state: "not_configured" | "disconnected" | "connected" | "revoked";
  login: string | null;
  install_url: string | null;
  message: string;
};

export type GitHubRepository = {
  installation_id: number;
  github_repository_id: number;
  owner: string;
  name: string;
  visibility: "public" | "private" | "internal";
  default_branch: string | null;
  updated_at: string | null;
  archived: boolean;
};

export type GitHubRepositoryList = {
  items: GitHubRepository[];
  installations: number;
  suspended_installations: number;
  truncated: boolean;
};

export type GitHubBranches = {
  items: string[];
  default_branch: string | null;
  truncated: boolean;
};

/** Reports what FORG has stored; it does not contact GitHub. */
export function getGitHubStatus(signal?: AbortSignal): Promise<GitHubStatus> {
  return request<GitHubStatus>("/api/v1/github/status", { signal });
}

export function startGitHubConnection(): Promise<{ authorize_url: string }> {
  return request<{ authorize_url: string }>("/api/v1/github/connect", { method: "POST" });
}

export function disconnectGitHub(): Promise<void> {
  return request<void>("/api/v1/github/connection", { method: "DELETE" });
}

export function listGitHubRepositories(): Promise<GitHubRepositoryList> {
  return request<GitHubRepositoryList>("/api/v1/github/repositories");
}

export function listGitHubBranches(
  installationId: number,
  repositoryId: number,
  signal?: AbortSignal,
): Promise<GitHubBranches> {
  return request<GitHubBranches>(
    `/api/v1/github/installations/${installationId}/repositories/${repositoryId}/branches`,
    { signal },
  );
}

/** Saves a snapshot of the branch, or returns the one FORG already has of its commit. */
export function selectGitHubRepository(
  installationId: number,
  repositoryId: number,
  branch?: string,
): Promise<Repository> {
  return request<Repository>("/api/v1/github/repositories/select", {
    method: "POST",
    body: JSON.stringify({
      installation_id: installationId,
      github_repository_id: repositoryId,
      ...(branch ? { branch } : {}),
    }),
  });
}

/** Next.js cuts longer request bodies off, which would damage the archive. */
export const MAX_UPLOAD_BYTES = 10 * 1024 * 1024;

export function uploadRepositoryZip(file: File): Promise<Repository> {
  return request<Repository>(
    `/api/v1/repositories/zip?filename=${encodeURIComponent(file.name)}`,
    { method: "POST", body: file, headers: { "Content-Type": "application/zip" } },
  );
}
