"use client";

import { useEffect, useState } from "react";
import {
  type IndexPhase,
  type IndexState,
  type InspectedHandler,
  useIndexTask,
  useRepositoryIndex,
} from "@/hooks/use-repository-index";
import { taskTitle } from "@/components/task-status";
import type { ForgTask } from "@/lib/api/client";

const phaseLabels: Record<IndexPhase, string> = {
  loading: "Checking",
  pending: "Not indexed",
  indexing: "Indexing",
  completed: "Indexed",
  failed: "Failed",
};

// Reuses the task status colours.
const phaseStyles: Record<IndexPhase, string> = {
  loading: "status-queued",
  pending: "status-queued",
  indexing: "status-testing",
  completed: "status-completed",
  failed: "status-failed",
};

export function IndexBadge({ phase, result }: Pick<IndexState, "phase" | "result">) {
  return (
    <span className={`task-status ${phaseStyles[phase]}`} role="status">
      <i />
      {phase === "pending" && result ? "Incomplete" : phaseLabels[phase]}
    </span>
  );
}

/** Counts are the backend's. It reports them per finished batch, not per file. */
function indexSummary({ phase, result, total }: IndexState): string {
  if (!result) {
    if (phase === "failed") return "Nothing was confirmed as indexed.";
    if (phase !== "indexing") return "Plans cannot search this repository's code yet.";
    return total === null
      ? "Reading and indexing the repository…"
      : `Indexing ${total} ${total === 1 ? "file" : "files"}…`;
  }
  const done = result.eligible_files - result.deferred_files - result.failed_files;
  const parts = [`${Math.max(0, done)} of ${result.eligible_files} files processed`];
  if (phase === "completed") {
    const chunks = Object.values(result.chunk_counts).reduce((sum, n) => sum + n, 0);
    parts.push(`${chunks} chunks in Pinecone`);
  }
  if (result.failed_files > 0) parts.push(`${result.failed_files} failed`);
  return parts.join(" · ");
}

/** What the backend last confirmed, and its error. */
export function IndexReport({ index }: { index: IndexState }) {
  const { phase, result, error } = index;
  return (
    <>
      {phase !== "loading" && <p>{indexSummary(index)}</p>}
      {result && result.eligible_files > 0 && phase === "indexing" && (
        <progress
          aria-label="Indexing progress"
          max={result.eligible_files}
          value={result.eligible_files - result.deferred_files}
        />
      )}
      {error && <p className="task-feedback failure" role="alert">{error}</p>}
    </>
  );
}

export function indexActionLabel({ phase, result }: Pick<IndexState, "phase" | "result">): string {
  if (phase === "indexing") return "Indexing…";
  if (phase === "failed") return "Retry indexing";
  return result ? "Continue indexing" : "Index repository";
}

type ComposerIndexProps = {
  repositoryId: string;
  tasks: ForgTask[];
  tasksLoading: boolean;
  activeTaskId: string | null;
  hasDescription: boolean;
  /** The composer is saving something. */
  busy: boolean;
  /** Saves the draft as a queued task. Null means that it was not saved. */
  onSaveTask: () => Promise<ForgTask | null>;
  onInspected: InspectedHandler;
};

/** Indexes the repository selected in the composer. Mount it once per repository. */
export function ComposerIndex(props: ComposerIndexProps) {
  const { repositoryId, tasks, tasksLoading, hasDescription, busy } = props;
  const { taskId, searching, search } = useIndexTask(repositoryId, tasks, props.activeTaskId);
  const index = useRepositoryIndex(taskId, props.onInspected);
  const { phase, start, refresh } = index;
  // A task that was saved for indexing, which starts as soon as its status is known.
  const [saved, setSaved] = useState<string | null>(null);
  const checking = tasksLoading || (searching && phase !== "indexing");
  const shown: IndexState = checking ? { ...index, phase: "loading" } : index;
  const waiting = checking || phase === "loading" || phase === "indexing" || saved !== null;
  const task = tasks.find((item) => item.id === taskId);
  const needsDescription = !task && !hasDescription;

  useEffect(() => {
    if (saved === null || saved !== taskId || checking || phase === "loading") return;
    setSaved(null);
    start();
  }, [saved, taskId, checking, phase, start]);

  async function handleIndex() {
    if (waiting || busy) return;
    if (task) return start();
    const created = await props.onSaveTask();
    if (created) setSaved(created.id);
  }

  return (
    <section className="composer-index" aria-label="Repository index">
      <div className="composer-index-bar">
        <span className="composer-index-title">Pinecone index</span>
        <IndexBadge phase={shown.phase} result={shown.result} />
        <span className="composer-index-actions">
          {phase !== "indexing" && (
            <button
              className="text-action"
              type="button"
              aria-label="Refresh index status"
              disabled={waiting}
              onClick={() => {
                search();
                refresh();
              }}
            >
              Refresh
            </button>
          )}
          {(checking || phase !== "completed") && (
            <button
              className="index-action"
              type="button"
              aria-describedby="composer-index-help"
              disabled={waiting || busy || needsDescription}
              onClick={() => void handleIndex()}
            >
              {indexActionLabel(shown)}
            </button>
          )}
        </span>
      </div>
      <IndexReport index={shown} />
      <p className="composer-index-help" id="composer-index-help">
        {checking || phase === "loading"
          ? "Reading the index status…"
          : phase === "indexing"
            ? "Keep this page open. Plans made before this finishes may miss some files."
            : phase === "completed"
              ? "Every plan for this snapshot can search it."
              : task
                ? `Runs under your task “${taskTitle(task)}”. All tasks with this snapshot share the index.`
                : hasDescription
                  ? "Indexing runs under a task, so this saves your description to the queue first. Plan it when indexing finishes."
                  : "Indexing runs under a task. Describe one below first."}
      </p>
    </section>
  );
}
