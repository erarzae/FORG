"use client";

import { useState } from "react";
import { repositoryLabel } from "@/components/repository-panel";
import { deleteRepository, type Repository } from "@/lib/api/client";

/** Confirms the deletion of a repository, and keeps a failure visible so it can be repeated. */
export function RepositoryDeletion({
  repository,
  taskCount,
  onDeleted,
  onFailed,
  onClose,
}: {
  repository: Repository;
  /** How many of the person's tasks use it. They are deleted with it. */
  taskCount: number;
  onDeleted: (deletedTasks: number) => void;
  onFailed: () => void;
  onClose: () => void;
}) {
  const [deleting, setDeleting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const tasks = taskCount === 1 ? "1 task" : `${taskCount} tasks`;
  const started = Boolean(repository.deletion_requested_at);

  async function confirm() {
    setDeleting(true);
    setError(null);
    try {
      // Without tasks here, the API refuses if it knows of any, and says so.
      onDeleted((await deleteRepository(repository.id, taskCount > 0)).deleted_tasks);
    } catch (deletionError) {
      setError(
        deletionError instanceof Error
          ? deletionError.message
          : "The repository could not be deleted.",
      );
      setDeleting(false);
      onFailed();
    }
  }

  return (
    <div className="confirm-backdrop">
      <section
        className="delete-confirmation"
        role="alertdialog"
        aria-modal="true"
        aria-labelledby="repository-deletion-title"
        aria-describedby="repository-deletion-copy"
        onKeyDown={(event) => {
          if (event.key === "Escape" && !deleting) onClose();
        }}
      >
        <h3 id="repository-deletion-title">
          {started ? "Finish deleting this repository?" : "Delete this repository from FORG?"}
        </h3>
        <p className="delete-confirmation-task">{repositoryLabel(repository)}</p>
        <p id="repository-deletion-copy">
          This permanently deletes FORG&apos;s snapshot and its Pinecone index
          {taskCount > 0 && `, and the ${tasks} that used it, with plans and results`}. Your
          repository on GitHub is not changed.
        </p>
        {error && <p className="task-feedback failure" role="alert">{error}</p>}
        <div className="delete-confirmation-actions">
          <button
            type="button"
            className="cancel-task"
            autoFocus
            disabled={deleting}
            onClick={onClose}
          >
            {started || error ? "Close" : "Keep repository"}
          </button>
          <button
            type="button"
            className="confirm-delete"
            disabled={deleting}
            onClick={() => void confirm()}
          >
            {deleting
              ? "Deleting…"
              : taskCount > 0
                ? `Delete repository and ${tasks}`
                : "Delete repository"}
          </button>
        </div>
      </section>
    </div>
  );
}
