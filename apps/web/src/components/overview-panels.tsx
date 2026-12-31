"use client";

import { useEffect, useState } from "react";
import { connectionLabels } from "@/components/app-shell";
import { configurationStage } from "@/components/execution-panel";
import { RepositoryDeletion } from "@/components/repository-deletion";
import { repositoryLabel } from "@/components/repository-panel";
import { formatTimestamp, TaskStatusBadge, taskTitle } from "@/components/task-status";
import type { ApiHealthState } from "@/hooks/use-api-health";
import {
  getPineconeStatus,
  listRepositories,
  type ExecutionStatus,
  type ForgTask,
  type PineconeStatus,
  type Repository,
} from "@/lib/api/client";

const MAX_ACTIVITY = 6;
const MAX_REPOSITORIES = 6;

function pineconeState(status: PineconeStatus): { label: string; style: string } {
  if (!status.enabled) return { label: "Disabled", style: "status-cancelled" };
  if (!status.configured) return { label: "Not configured", style: "status-queued" };
  if (!status.connected) return { label: "Unreachable", style: "status-failed" };
  if (!status.index_exists) return { label: "No index", style: "status-failed" };
  if (!status.compatible) return { label: "Incompatible index", style: "status-failed" };
  return { label: "Ready", style: "status-completed" };
}

const runtimeStates = {
  sprite: { label: "In a Sprite", style: "status-completed" },
  backend: { label: "In the backend", style: "status-completed" },
  not_configured: { label: "Not configured", style: "status-queued" },
};

const plannerStates = {
  configured: { label: "Configured", style: "status-completed" },
  not_configured: { label: "Not configured", style: "status-queued" },
};

const unknown = { label: "Unknown", style: "status-queued" };

/** Shows only what the API reports; anything it does not report says so. */
export function SystemPanel({
  health,
  execution,
}: {
  health: ApiHealthState;
  execution: ExecutionStatus | null;
}) {
  const executionShown = configurationStage(execution);
  const [pinecone, setPinecone] = useState<PineconeStatus | null>(null);
  const [checking, setChecking] = useState(false);
  const [checkError, setCheckError] = useState<string | null>(null);
  const { connection, error } = health;
  const runtime = health.agentRuntime ? runtimeStates[health.agentRuntime] : unknown;
  const planner = health.planner ? plannerStates[health.planner] : unknown;

  // Only on request: this makes the backend contact Pinecone.
  async function checkPinecone() {
    setChecking(true);
    setCheckError(null);
    try {
      setPinecone(await getPineconeStatus());
    } catch (statusError) {
      setPinecone(null);
      setCheckError(
        statusError instanceof Error ? statusError.message : "Pinecone could not be checked.",
      );
    } finally {
      setChecking(false);
    }
  }

  const pineconeShown = checking
    ? { label: "Checking", style: "status-testing" }
    : pinecone
      ? pineconeState(pinecone)
      : { label: checkError ? "Check failed" : "Not checked", style: checkError ? "status-failed" : "status-queued" };

  return (
    <section className="panel" id="system" aria-labelledby="system-heading">
      <header className="panel-bar"><h2 id="system-heading">System</h2></header>
      <dl className="rows">
        <div><dt>Web</dt><dd className="state status-completed">Ready</dd></div>
        <div><dt>API</dt><dd className={`state connection-${connection}`}>{connectionLabels[connection]}</dd></div>
        <div>
          <dt>Agent runtime</dt>
          <dd className={`state ${runtime.style}`}>{runtime.label}</dd>
        </div>
        <div><dt>Execution</dt><dd className={`state ${executionShown.style}`}>{executionShown.label}</dd></div>
        <div><dt>Planner (Gemini)</dt><dd className={`state ${planner.style}`}>{planner.label}</dd></div>
        <div>
          <dt>Pinecone</dt>
          <dd>
            <span className={`state ${pineconeShown.style}`} aria-live="polite">{pineconeShown.label}</span>
            <button
              type="button"
              className="text-action"
              aria-label="Check Pinecone"
              disabled={checking}
              onClick={() => void checkPinecone()}
            >
              Check
            </button>
          </dd>
        </div>
      </dl>
      {error && <p className="panel-note failure">{error}</p>}
      {checkError && <p className="panel-note failure">{checkError}</p>}
      {pinecone && <p className="panel-note">{pinecone.message} Index: {pinecone.index_name}</p>}
      <p className="panel-note">
        FORG changes code only after an approval for each run.
        {execution && ` Remote execution: ${execution.message}`}
      </p>
    </section>
  );
}

export function WorkspacePanel({
  tasks,
  activeCount,
  selectedRepositoryId,
  connected,
  onRepositoryDeleted,
}: {
  tasks: ForgTask[];
  activeCount: number;
  selectedRepositoryId: string | null;
  connected: boolean;
  onRepositoryDeleted: (repositoryId: string, deletedTasks: number) => void;
}) {
  const [repositories, setRepositories] = useState<Repository[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [showAll, setShowAll] = useState(false);
  const [deletingId, setDeletingId] = useState<string | null>(null);
  const [version, setVersion] = useState(0);
  const deleting = repositories?.find((item) => item.id === deletingId) ?? null;
  // Load again when a task gets a repository, or when the API comes back.
  const attached = Array.from(new Set(tasks.map((task) => task.repository_id).filter(Boolean)))
    .sort()
    .join();

  useEffect(() => {
    const controller = new AbortController();
    listRepositories(controller.signal)
      .then((result) => {
        if (controller.signal.aborted) return;
        setRepositories(result.items);
        setFailed(false);
      })
      .catch(() => {
        if (!controller.signal.aborted) setFailed(true);
      });
    return () => controller.abort();
  }, [attached, connected, version]);

  // The selected task's repository is always among those shown.
  const shown = [...(repositories ?? [])]
    .sort((a, b) => Number(b.id === selectedRepositoryId) - Number(a.id === selectedRepositoryId))
    .slice(0, showAll ? undefined : MAX_REPOSITORIES);

  return (
    <section className="panel" id="repositories" aria-labelledby="workspace-heading">
      <header className="panel-bar"><h2 id="workspace-heading">Workspace</h2><span>local</span></header>
      <dl className="rows">
        <div><dt>Active tasks</dt><dd>{activeCount}</dd></div>
        <div><dt>Finished tasks</dt><dd>{tasks.length - activeCount}</dd></div>
        <div><dt>Repositories</dt><dd>{repositories?.length ?? "–"}</dd></div>
      </dl>
      {failed ? (
        <p className="panel-note failure">Repositories could not be loaded.</p>
      ) : repositories?.length === 0 ? (
        <p className="panel-note">No repositories yet. Select one in the new task box.</p>
      ) : (
        <ul className="repository-list" aria-label="Saved repositories">
          {shown.map((repository) => (
            <li key={repository.id} className={repository.id === selectedRepositoryId ? "selected" : undefined}>
              <span>{repositoryLabel(repository)}</span>
              {repository.id === selectedRepositoryId && <small>selected task</small>}
              {repository.deletion_requested_at && (
                <small className="failure">Deletion is not finished</small>
              )}
              <button
                type="button"
                className="text-action"
                aria-label={`${repository.deletion_requested_at ? "Finish deleting" : "Delete"} ${repositoryLabel(repository)}`}
                onClick={() => setDeletingId(repository.id)}
              >
                {repository.deletion_requested_at ? "Finish deleting" : "Delete"}
              </button>
            </li>
          ))}
        </ul>
      )}
      {repositories && repositories.length > shown.length && (
        <p className="panel-note">
          {repositories.length - shown.length} more not shown{" "}
          <button type="button" className="text-action" onClick={() => setShowAll(true)}>
            Show all
          </button>
        </p>
      )}
      {deleting && (
        <RepositoryDeletion
          key={deleting.id}
          repository={deleting}
          taskCount={tasks.filter((task) => task.repository_id === deleting.id).length}
          onDeleted={(deletedTasks) => {
            setDeletingId(null);
            setVersion((current) => current + 1);
            onRepositoryDeleted(deleting.id, deletedTasks);
          }}
          onFailed={() => setVersion((current) => current + 1)}
          onClose={() => setDeletingId(null)}
        />
      )}
    </section>
  );
}

export function ActivityPanel({
  tasks,
  loading,
  onOpen,
}: {
  tasks: ForgTask[];
  loading: boolean;
  onOpen: (taskId: string) => void;
}) {
  const recent = [...tasks]
    .sort((left, right) => Date.parse(right.updated_at) - Date.parse(left.updated_at))
    .slice(0, MAX_ACTIVITY);

  return (
    <section className="panel" id="activity" aria-labelledby="activity-heading">
      <header className="panel-bar"><h2 id="activity-heading">Recent activity</h2></header>
      {recent.length === 0 ? (
        <p className="panel-empty">{loading ? "Loading activity…" : "No task activity yet."}</p>
      ) : (
        <ul className="activity-list">
          {recent.map((task) => (
            <li key={task.id}>
              <button type="button" aria-label={`Open ${taskTitle(task)}`} onClick={() => onOpen(task.id)}>
                <span className="activity-meta">
                  <time dateTime={task.updated_at}>{formatTimestamp(task.updated_at)}</time>
                  <TaskStatusBadge status={task.status} />
                </span>
                <span className="activity-title">{taskTitle(task)}</span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
