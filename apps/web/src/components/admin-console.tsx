"use client";

import { useState, type FormEvent, type ReactNode } from "react";
import { AppShell } from "@/components/app-shell";
import { configurationStage } from "@/components/execution-panel";
import { formatTimestamp } from "@/components/task-status";
import { useApiHealth } from "@/hooks/use-api-health";
import { useExecutionStatus } from "@/hooks/use-execution";
import { usePages } from "@/hooks/use-pages";
import {
  createInvitation,
  listAccounts,
  listAuditEvents,
  listInvitations,
  reinstateAccount,
  revokeInvitation,
  suspendAccount,
  type Account,
  type AuditEvent,
  type Invitation,
} from "@/lib/api/admin";

type AdminConsoleProps = { email: string; inviteOnly: boolean; signOut: () => Promise<void> };
type Notice = { kind: "success" | "failure"; text: string } | null;

function accountName(account: Account): string {
  return account.email ?? (account.github_user_id ? `GitHub ${account.github_user_id}` : account.id);
}

function accountState(account: Account): { label: string; style: string } {
  if (account.status === "suspended") return { label: "suspended", style: "status-failed" };
  if (account.is_admin) return { label: "administrator", style: "status-planning" };
  return account.has_access
    ? { label: "active", style: "status-completed" }
    : { label: "no access", style: "status-queued" };
}

function invitationState(invitation: Invitation): { label: string; style: string } {
  if (invitation.redeemed_at) return { label: "used", style: "status-completed" };
  if (invitation.revoked_at) return { label: "revoked", style: "status-cancelled" };
  return new Date(invitation.expires_at).getTime() <= Date.now()
    ? { label: "expired", style: "status-cancelled" }
    : { label: "open", style: "status-planning" };
}

function count(value: number, one: string, many: string): string {
  return `${value} ${value === 1 ? one : many}`;
}

function PagedPanel<T extends { id: string | number }>({
  id,
  title,
  list,
  empty,
  children,
  row,
}: {
  id: string;
  title: string;
  list: ReturnType<typeof usePages<T>>;
  empty: string;
  children?: ReactNode;
  row: (item: T) => ReactNode;
}) {
  return (
    <section className="panel" aria-labelledby={`${id}-heading`}>
      <header className="panel-bar">
        <h2 id={`${id}-heading`}>{title}</h2>
        <span>{list.items ? list.total : ""}</span>
      </header>
      {children}
      {list.error && <p className="panel-empty failure" role="alert">{list.error}</p>}
      {!list.items && !list.error && <p className="panel-empty">Loading…</p>}
      {list.items?.length === 0 && <p className="panel-empty">{empty}</p>}
      <ul className="record-list">
        {list.items?.map((item) => <li key={item.id}>{row(item)}</li>)}
      </ul>
      {list.items && list.items.length < list.total && (
        <p className="panel-empty">
          <button className="cancel-task" type="button" onClick={() => void list.more()}>
            Show more
          </button>
        </p>
      )}
    </section>
  );
}

function StatusDialog({
  account,
  onClose,
  onDone,
}: {
  account: Account;
  onClose: () => void;
  onDone: (notice: Notice) => void;
}) {
  const suspend = account.status === "active";
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function confirm(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      if (!suspend) {
        await reinstateAccount(account.id, reason.trim());
        onDone({ kind: "success", text: `${accountName(account)} can use FORG again.` });
        return;
      }
      const result = await suspendAccount(account.id, reason.trim());
      const stopped = count(result.executions_cancelled, "execution was", "executions were");
      onDone(
        result.sessions_revoked === null
          ? {
              kind: "failure",
              text:
                `${accountName(account)} is suspended and FORG refuses every request. ${stopped} ` +
                "told to stop. WorkOS could not be reached, so the sign-in sessions still exist: " +
                "use End sessions to try again.",
            }
          : {
              kind: "success",
              text:
                `${accountName(account)} is suspended. ${stopped} told to stop and ` +
                `${count(result.sessions_revoked, "session was", "sessions were")} ended.`,
            },
      );
    } catch (problem) {
      setError(problem instanceof Error ? problem.message : "The account could not be changed.");
      setBusy(false);
    }
  }

  return (
    <div className="confirm-backdrop">
      <form
        className="delete-confirmation repository-form"
        role="alertdialog"
        aria-modal="true"
        aria-labelledby="status-dialog-title"
        aria-describedby="status-dialog-copy"
        onSubmit={(event) => void confirm(event)}
        onKeyDown={(event) => {
          if (event.key === "Escape" && !busy) onClose();
        }}
      >
        <h3 id="status-dialog-title">{suspend ? "Suspend this account?" : "Reinstate this account?"}</h3>
        <p className="delete-confirmation-task">{accountName(account)}</p>
        <p id="status-dialog-copy">
          {suspend
            ? "FORG refuses all of their requests at once, stops their executions, and ends their sessions. Their work is kept."
            : "They can sign in and use FORG again. The record of the suspension is kept."}
        </p>
        <label htmlFor="status-reason">Reason (kept in the audit history)</label>
        <input
          id="status-reason"
          value={reason}
          maxLength={500}
          autoFocus
          disabled={busy}
          onChange={(event) => setReason(event.target.value)}
        />
        {error && <p className="task-feedback failure" role="alert">{error}</p>}
        <div className="delete-confirmation-actions">
          <button className="cancel-task" type="button" disabled={busy} onClick={onClose}>
            Keep as it is
          </button>
          <button
            className={suspend ? "confirm-delete" : "plan-task"}
            type="submit"
            disabled={busy || !reason.trim()}
          >
            {busy ? "Saving…" : suspend ? "Suspend account" : "Reinstate account"}
          </button>
        </div>
      </form>
    </div>
  );
}

function InvitationForm({ onCreated }: { onCreated: () => void }) {
  const [username, setUsername] = useState("");
  const [days, setDays] = useState(7);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [created, setCreated] = useState<{ login: string; code: string } | null>(null);

  async function invite(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    setCreated(null);
    try {
      const { invitation, code } = await createInvitation(username.trim(), days);
      setCreated({ login: invitation.github_login, code });
      setUsername("");
      onCreated();
    } catch (problem) {
      setError(problem instanceof Error ? problem.message : "The invitation was not created.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="panel-body record-form">
      <form className="repository-form" onSubmit={(event) => void invite(event)}>
        <label htmlFor="invite-username">GitHub username</label>
        <div className="invitation-fields">
          <input
            id="invite-username"
            value={username}
            maxLength={39}
            autoComplete="off"
            spellCheck={false}
            onChange={(event) => setUsername(event.target.value)}
          />
          <select
            aria-label="Expires after"
            value={days}
            onChange={(event) => setDays(Number(event.target.value))}
          >
            {[1, 7, 14, 30].map((value) => (
              <option key={value} value={value}>{count(value, "day", "days")}</option>
            ))}
          </select>
          <button className="plan-task" type="submit" disabled={busy || !username.trim()}>
            {busy ? "Creating…" : "Invite"}
          </button>
        </div>
      </form>
      {error && <p className="task-feedback failure" role="alert">{error}</p>}
      {created && (
        <div className="task-feedback success" role="status">
          <p>Send this code to {created.login}. It is shown only now and works once, for that GitHub account only.</p>
          <code className="invitation-code">{created.code}</code>
        </div>
      )}
    </div>
  );
}

/** Only for FORG_SIGNUP_MODE=invite_only; with public registration there is nothing to invite to. */
function InvitationsPanel({
  attempt,
  onCreated,
}: {
  attempt: (action: () => Promise<Notice>) => Promise<void>;
  onCreated: () => void;
}) {
  const invitations = usePages<Invitation>(listInvitations);
  return (
    <PagedPanel
      id="invitations"
      title="Invitations"
      list={invitations}
      empty="No invitations yet."
      row={(invitation) => {
        const state = invitationState(invitation);
        return (
          <>
            <div className="record-heading">
              <strong>{invitation.github_login}</strong>
              <span className={`state ${state.style}`}>{state.label}</span>
            </div>
            <small>
              GitHub ID {invitation.github_user_id} · expires {formatTimestamp(invitation.expires_at)}
            </small>
            {state.label === "open" && (
              <div className="record-actions">
                <button
                  className="cancel-task"
                  type="button"
                  aria-label={`Revoke the invitation of ${invitation.github_login}`}
                  onClick={() =>
                    void attempt(async () => {
                      await revokeInvitation(invitation.id);
                      void invitations.refresh();
                      return {
                        kind: "success",
                        text: `The invitation of ${invitation.github_login} no longer works.`,
                      };
                    })
                  }
                >
                  Revoke
                </button>
              </div>
            )}
          </>
        );
      }}
    >
      <InvitationForm
        onCreated={() => {
          void invitations.refresh();
          onCreated();
        }}
      />
    </PagedPanel>
  );
}

function describeDetail(event: AuditEvent): string {
  return Object.entries(event.detail)
    // The person is already named as the one who did it.
    .filter(([name]) => name !== "subject" || !event.actor_user_id)
    .map(([name, value]) => `${name.replaceAll("_", " ")}: ${String(value)}`)
    .join(", ");
}

export function AdminConsole({ email, inviteOnly, signOut }: AdminConsoleProps) {
  const health = useApiHealth();
  const execution = useExecutionStatus(health.connection === "connected");
  const accounts = usePages<Account>(listAccounts);
  const audit = usePages<AuditEvent>(listAuditEvents);
  const [changing, setChanging] = useState<Account | null>(null);
  const [notice, setNotice] = useState<Notice>(null);

  const person = (id: string | null) => {
    const account = accounts.items?.find((item) => item.id === id);
    return account ? accountName(account) : id;
  };

  function report(result: Notice) {
    setChanging(null);
    setNotice(result);
    void accounts.refresh();
    void audit.refresh();
  }

  async function attempt(action: () => Promise<Notice>) {
    setNotice(null);
    try {
      setNotice(await action());
    } catch (problem) {
      const text = problem instanceof Error ? problem.message : "The change was not made.";
      setNotice({ kind: "failure", text });
    }
    void audit.refresh();
  }

  return (
    <AppShell
      current="accounts"
      isAdmin
      connection={health.connection}
      connectionError={health.error}
      executionLabel={configurationStage(execution).label}
      email={email}
      signOut={signOut}
    >
      {notice && (
        <p className={`task-feedback ${notice.kind}`} role={notice.kind === "failure" ? "alert" : "status"}>
          {notice.text}
        </p>
      )}
      <div className="admin-grid">
        <PagedPanel
          id="accounts"
          title="Accounts"
          list={accounts}
          empty="Nobody has signed in yet."
          row={(account) => {
            const state = accountState(account);
            return (
              <>
                <div className="record-heading">
                  <strong>{accountName(account)}</strong>
                  <span className={`state ${state.style}`}>{state.label}</span>
                </div>
                <small>
                  GitHub ID {account.github_user_id ?? "not verified"} · registered{" "}
                  {formatTimestamp(account.created_at)}
                  {account.last_seen_at && ` · last seen ${formatTimestamp(account.last_seen_at)}`}
                </small>
                <small>
                  {count(account.task_count, "task", "tasks")} ·{" "}
                  {count(account.repository_count, "repository", "repositories")} ·{" "}
                  {count(account.execution_count, "execution", "executions")}
                  {account.last_task_at && ` · last task ${formatTimestamp(account.last_task_at)}`}
                </small>
                {account.status_changed_at && (
                  <small>
                    {account.status === "suspended" ? "Suspended" : "Reinstated"}{" "}
                    {formatTimestamp(account.status_changed_at)}: {account.status_reason}
                  </small>
                )}
                {!account.is_admin && (
                  <div className="record-actions">
                    <button
                      className={account.status === "active" ? "confirm-delete" : "plan-task"}
                      type="button"
                      aria-label={`${account.status === "active" ? "Suspend" : "Reinstate"} ${accountName(account)}`}
                      onClick={() => setChanging(account)}
                    >
                      {account.status === "active" ? "Suspend" : "Reinstate"}
                    </button>
                    {account.status === "suspended" && (
                      <button
                        className="cancel-task"
                        type="button"
                        aria-label={`End sessions of ${accountName(account)}`}
                        onClick={() =>
                          void attempt(async () => {
                            // Repeating a suspension only ends what is still running.
                            const result = await suspendAccount(account.id, "End remaining sessions");
                            return result.sessions_revoked === null
                              ? { kind: "failure", text: "WorkOS could not be reached. Try again later." }
                              : {
                                  kind: "success",
                                  text: `${count(result.sessions_revoked, "session was", "sessions were")} ended.`,
                                };
                          })
                        }
                      >
                        End sessions
                      </button>
                    )}
                  </div>
                )}
              </>
            );
          }}
        />
        <div className="overview-column">
          {inviteOnly && <InvitationsPanel attempt={attempt} onCreated={() => void audit.refresh()} />}
          <PagedPanel
            id="audit"
            title="Audit history"
            list={audit}
            empty="Nothing recorded yet."
            row={(event) => (
              <>
                <div className="record-heading">
                  <strong>{event.action.replace(".", " ").replaceAll("_", " ")}</strong>
                  <span className={`state ${event.kind === "admin" ? "status-planning" : "status-queued"}`}>
                    {event.kind}
                  </span>
                </div>
                <small>
                  {formatTimestamp(event.at)}
                  {event.actor_user_id && ` · by ${person(event.actor_user_id)}`}
                  {event.target_user_id &&
                    event.target_user_id !== event.actor_user_id &&
                    ` · account ${person(event.target_user_id)}`}
                </small>
                {describeDetail(event) && <small>{describeDetail(event)}</small>}
              </>
            )}
          />
        </div>
      </div>
      {changing && (
        <StatusDialog account={changing} onClose={() => setChanging(null)} onDone={report} />
      )}
    </AppShell>
  );
}
