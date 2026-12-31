import { request } from "@/lib/api/client";

export type Page<T> = { items: T[]; total: number };

export type Account = {
  id: string;
  github_user_id: string | null;
  email: string | null;
  created_at: string;
  last_seen_at: string | null;
  has_access: boolean;
  is_admin: boolean;
  status: "active" | "suspended";
  status_changed_at: string | null;
  status_reason: string | null;
  task_count: number;
  repository_count: number;
  execution_count: number;
  last_task_at: string | null;
};

export type Invitation = {
  id: string;
  github_user_id: string;
  github_login: string;
  created_by: string;
  created_at: string;
  expires_at: string;
  redeemed_at: string | null;
  revoked_at: string | null;
};

export type AuditEvent = {
  id: number;
  at: string;
  kind: "admin" | "security";
  action: string;
  actor_user_id: string | null;
  target_user_id: string | null;
  detail: Record<string, unknown>;
};

export const PAGE_SIZE = 50;

function page<T>(name: string) {
  return (offset: number) =>
    request<Page<T>>(`/api/v1/admin/${name}?limit=${PAGE_SIZE}&offset=${offset}`);
}

export const listAccounts = page<Account>("accounts");
export const listInvitations = page<Invitation>("invitations");
export const listAuditEvents = page<AuditEvent>("audit");

function post<T>(path: string, body?: unknown): Promise<T> {
  return request<T>(`/api/v1/admin/${path}`, {
    method: "POST",
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
  });
}

export function suspendAccount(id: string, reason: string) {
  return post<{ executions_cancelled: number; sessions_revoked: number | null }>(
    `accounts/${encodeURIComponent(id)}/suspend`,
    { reason },
  );
}

export function reinstateAccount(id: string, reason: string) {
  return post<void>(`accounts/${encodeURIComponent(id)}/reinstate`, { reason });
}

/** The code is in this answer only. */
export function createInvitation(githubUsername: string, days: number) {
  return post<{ invitation: Invitation; code: string }>("invitations", {
    github_username: githubUsername,
    expires_in_days: days,
  });
}

export function revokeInvitation(id: string) {
  return post<void>(`invitations/${encodeURIComponent(id)}/revoke`);
}
