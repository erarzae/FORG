"use client";

import { type FormEvent, useEffect, useState } from "react";
import { useTasks } from "@/hooks/use-tasks";
import {
  getTask,
  getTaskPlan,
  getTaskRepositoryInspection,
  inspectTaskRepository,
  startTaskPlanning,
  type ForgTask,
  type RepositoryInspection,
  type TaskPlan,
  type TaskStatus,
} from "@/lib/api/client";

type DeleteConfirmation =
  | { kind: "task"; task: ForgTask }
  | { kind: "history" }
  | null;

const terminalStatuses = new Set(["completed", "failed", "cancelled"]);

const statusLabels: Record<TaskStatus, string> = {
  queued: "Queued",
  analyzing: "Analyzing",
  planning: "Planning",
  executing: "Executing",
  testing: "Testing",
  completed: "Completed",
  failed: "Failed",
  cancelled: "Cancelled",
};

function formatTimestamp(value: string): string {
  return new Intl.DateTimeFormat(undefined, {
    dateStyle: "medium",
    timeStyle: "short",
  }).format(new Date(value));
}

function TaskStatusBadge({ status }: { status: TaskStatus }) {
  return (
    <span className={`task-status status-${status}`}>
      <i />
      {statusLabels[status]}
    </span>
  );
}

export function TaskWorkspace() {
  const { tasks, loading, error, submit, cancel, refresh, remove, clearHistory } = useTasks();
  const [description, setDescription] = useState("");
  const [selectedTaskId, setSelectedTaskId] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [submissionMessage, setSubmissionMessage] = useState<string | null>(null);
  const [selectedTask, setSelectedTask] = useState<ForgTask | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [plan, setPlan] = useState<TaskPlan | null>(null);
  const [planning, setPlanning] = useState(false);
  const [inspection, setInspection] = useState<RepositoryInspection | null>(null);
  const [inspecting, setInspecting] = useState(false);
  const [deleteConfirmation, setDeleteConfirmation] = useState<DeleteConfirmation>(null);
  const [deleting, setDeleting] = useState(false);
  const [successMessage, setSuccessMessage] = useState<string | null>(null);
  const selectedListTask = tasks.find((task) => task.id === selectedTaskId);
  const terminalTaskCount = tasks.filter((task) => terminalStatuses.has(task.status)).length;
  const activeTaskCount = tasks.filter((task) => !terminalStatuses.has(task.status)).length;
  const recentTasks = [...tasks]
    .sort((left, right) => Date.parse(right.updated_at) - Date.parse(left.updated_at))
    .slice(0, 3);

  useEffect(() => {
    if (!selectedTaskId) {
      setSelectedTask(null);
      return;
    }

    const controller = new AbortController();
    setDetailLoading(true);
    setDetailError(null);
    setPlan(null);
    setInspection(null);
    getTask(selectedTaskId, controller.signal)
      .then((task) => {
        if (controller.signal.aborted) return;
        setSelectedTask(task);
        void getTaskRepositoryInspection(task.id, controller.signal)
          .then((result) => {
            if (!controller.signal.aborted) setInspection(result);
          })
          .catch(() => {
            // A task may not have an inspection yet.
          });
        if (task.status === "planning") {
          void getTaskPlan(task.id)
            .then((result) => {
              if (!controller.signal.aborted) setPlan(result.plan);
            })
            .catch(() => {
              // A planning request may still be in progress; the task status remains authoritative.
            });
        }
      })
      .catch((error: unknown) => {
        if (!controller.signal.aborted) {
          setDetailError(
            error instanceof Error ? error.message : "Could not load task details.",
          );
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) setDetailLoading(false);
      });
    return () => controller.abort();
  }, [selectedTaskId, selectedListTask?.updated_at]);

  async function handlePlan(task: ForgTask) {
    setPlanning(true);
    setActionError(null);
    setPlan(null);
    try {
      const result = await startTaskPlanning(task.id);
      setPlan(result.plan);
      await refresh();
    } catch (planningError) {
      setActionError(
        planningError instanceof Error
          ? planningError.message
          : "FORG could not create a plan.",
      );
      try {
        const updatedTask = await getTask(task.id);
        if (selectedTaskId === task.id) setSelectedTask(updatedTask);
      } catch {
        // Keep the original planning failure visible if task refresh also fails.
      }
      await refresh();
    } finally {
      setPlanning(false);
    }
  }

  async function handleInspectRepository(task: ForgTask) {
    setInspecting(true);
    setActionError(null);
    try {
      const result = await inspectTaskRepository(task.id);
      if (selectedTaskId === task.id) setInspection(result);
    } catch (inspectionError) {
      setActionError(
        inspectionError instanceof Error
          ? inspectionError.message
          : "Repository inspection failed.",
      );
    } finally {
      setInspecting(false);
    }
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setSubmitting(true);
    setActionError(null);
    setSubmissionMessage(null);
    try {
      const task = await submit(description);
      setDescription("");
      setSelectedTaskId(task.id);
      setSubmissionMessage("Task submitted and saved in the queue.");
    } catch (submitError) {
      setActionError(
        submitError instanceof Error ? submitError.message : "Task submission failed.",
      );
    } finally {
      setSubmitting(false);
    }
  }

  async function handleCancel(task: ForgTask) {
    setActionError(null);
    try {
      await cancel(task.id);
    } catch (cancelError) {
      setActionError(
        cancelError instanceof Error ? cancelError.message : "Task cancellation failed.",
      );
    }
  }

  async function handleConfirmDeletion() {
    if (!deleteConfirmation || deleting) return;
    setDeleting(true);
    setActionError(null);
    setSuccessMessage(null);
    try {
      if (deleteConfirmation.kind === "task") {
        const { task } = deleteConfirmation;
        await remove(task.id);
        if (selectedTaskId === task.id) setSelectedTaskId(null);
        setSuccessMessage("Task history deleted.");
      } else {
        const deletedCount = await clearHistory();
        if (selectedListTask && terminalStatuses.has(selectedListTask.status)) {
          setSelectedTaskId(null);
        }
        setSuccessMessage(
          deletedCount === 1
            ? "1 historical task deleted."
            : `${deletedCount} historical tasks deleted.`,
        );
      }
      setDeleteConfirmation(null);
    } catch (deletionError) {
      setActionError(
        deletionError instanceof Error
          ? deletionError.message
          : "Task history could not be deleted.",
      );
    } finally {
      setDeleting(false);
    }
  }

  return (
    <section className="task-workspace" id="tasks" aria-labelledby="tasks-heading">
      <div className="task-workspace-heading">
        <div>
          <div className="eyebrow">TASK WORKSPACE</div>
          <h2 id="tasks-heading">What are we building today?</h2>
          <p>Describe a development task. FORG can prepare a plan; code execution is not configured.</p>
        </div>
        <span className="workspace-context"><i aria-hidden="true" /> No repository picker</span>
      </div>

      <form className="task-form" onSubmit={handleSubmit}>
        <label className="sr-only" htmlFor="task-description">Describe a development task for FORG</label>
        <div className="task-input-line">
          <span className="prompt-mark" aria-hidden="true">$</span>
          <textarea
            id="task-description"
            value={description}
            onChange={(event) => setDescription(event.target.value)}
            placeholder="Describe a development task for FORG..."
            maxLength={10_000}
            required
            rows={3}
          />
        </div>
        <div className="task-form-footer">
          <span>Tasks are saved to the queue. They do not execute automatically.</span>
          <button type="submit" disabled={submitting || !description.trim()}>
            <span aria-hidden="true">↗</span> {submitting ? "Submitting…" : "Start task"}
          </button>
        </div>
      </form>
      {submissionMessage && <p className="task-feedback success" role="status">{submissionMessage}</p>}
      {(error || actionError) && <p className="task-feedback failure" role="alert">{actionError ?? error}</p>}

      <section className="activity-panel" aria-labelledby="activity-heading">
        <div className="activity-heading">
          <div>
            <div className="eyebrow">PERSISTED TASK RECORDS</div>
            <h3 id="activity-heading">Recent task activity</h3>
          </div>
          <span className="active-count"><i aria-hidden="true" /> {activeTaskCount} active</span>
        </div>
        {loading && tasks.length === 0 ? (
          <p className="activity-empty">Loading saved task activity…</p>
        ) : recentTasks.length === 0 ? (
          <p className="activity-empty">No task activity yet. Submit a brief to get started.</p>
        ) : (
          <ul className="activity-list">
            {recentTasks.map((task) => (
              <li key={task.id}>
                <span className={`activity-marker status-${task.status}`} aria-hidden="true" />
                <span className="activity-copy">
                  <strong>{task.description.split("\n")[0]}</strong>
                  <small>{task.id} · Updated {formatTimestamp(task.updated_at)}</small>
                </span>
                <TaskStatusBadge status={task.status} />
              </li>
            ))}
          </ul>
        )}
      </section>

      <div className="task-history-layout">
        <div className="task-history" role="region" aria-label="Task history">
          <div className="task-subheading task-history-heading">
            <h3>Task history</h3>
            <span className="history-count">{tasks.length} saved · {terminalTaskCount} finished</span>
            <button
              type="button"
              className="clear-history"
              disabled={terminalTaskCount === 0 || deleting}
              onClick={() => setDeleteConfirmation({ kind: "history" })}
            >
              {deleting && deleteConfirmation?.kind === "history" ? "Clearing…" : "Clear history"}
            </button>
          </div>
          {loading && tasks.length === 0 ? (
            <p className="task-empty">Loading task history…</p>
          ) : tasks.length === 0 ? (
            <p className="task-empty">No tasks have been submitted yet.</p>
          ) : (
            <ul className="task-list">
              {tasks.map((task) => (
                <li className="task-list-item" key={task.id}>
                  <div className="task-row-wrap">
                    <button
                      type="button"
                      className={`task-row${task.id === selectedTaskId ? " selected" : ""}`}
                      onClick={() => setSelectedTaskId(task.id)}
                    >
                      <span className="task-row-copy">
                        <strong>{task.description.split("\n")[0]}</strong>
                        <small>{formatTimestamp(task.created_at)}</small>
                      </span>
                      <TaskStatusBadge status={task.status} />
                    </button>
                    {terminalStatuses.has(task.status) && (
                      <button
                        type="button"
                        className="delete-task"
                        aria-label={`Delete task: ${task.description.split("\n")[0]}`}
                        title="Delete task"
                        disabled={deleting}
                        onClick={() => setDeleteConfirmation({ kind: "task", task })}
                      >
                        <svg aria-hidden="true" viewBox="0 0 16 16">
                          <path d="M3.5 4.5h9m-8 0 .5 9h5l.5-9M6 4.5V3h4v1.5M6.5 6.5v5m3-5v5" />
                        </svg>
                      </button>
                    )}
                  </div>
                </li>
              ))}
            </ul>
          )}
        </div>

        <aside className="task-detail" aria-label="Selected task details">
          {selectedTask ? (
            <>
              <div className="task-subheading"><h3>Task details</h3><TaskStatusBadge status={selectedTask.status} /></div>
              <p className="task-description">{selectedTask.description}</p>
              <dl>
                <div><dt>Task ID</dt><dd>{selectedTask.id}</dd></div>
                <div><dt>Created</dt><dd>{formatTimestamp(selectedTask.created_at)}</dd></div>
                <div><dt>Updated</dt><dd>{formatTimestamp(selectedTask.updated_at)}</dd></div>
              </dl>
              {selectedTask.status === "queued" && (
                <p className="queued-explanation">This task is queued and persisted. It is not executing: no worker or code execution is configured.</p>
              )}
              {selectedTask.error && <p className="task-feedback failure">{selectedTask.error}</p>}
              {selectedTask.status === "queued" && (
                <div className="task-detail-actions">
                  <button className="plan-task" type="button" disabled={planning} onClick={() => void handlePlan(selectedTask)}>
                    {planning ? "Planning…" : "Generate plan"}
                  </button>
                  <button className="cancel-task" type="button" disabled={inspecting} onClick={() => void handleInspectRepository(selectedTask)}>
                    {inspecting ? "Inspecting…" : inspection ? "Refresh repository inspection" : "Inspect repository"}
                  </button>
                  <button className="cancel-task" type="button" onClick={() => void handleCancel(selectedTask)}>
                    Cancel queued task
                  </button>
                </div>
              )}
              {inspection && (
                <section className="generated-plan" aria-label="Repository inspection">
                  <h4>Repository inspection · {inspection.workspace_name}</h4>
                  <p><strong>Languages:</strong> {inspection.detected_languages.join(", ") || "Not detected"}</p>
                  <p><strong>Frameworks:</strong> {inspection.frameworks.join(", ") || "Not detected"}</p>
                  <p><strong>Dependency manifests:</strong> {inspection.dependency_manifests.join(", ") || "None detected"}</p>
                  <h4>Directory and file structure</h4>
                  <ul>{inspection.structure.slice(0, 80).map((path) => <li key={path}><code>{path}</code></li>)}</ul>
                  <h4>Important files</h4>
                  <ul>{inspection.important_files.map((path) => <li key={path}><code>{path}</code></li>)}</ul>
                  {inspection.test_commands.length > 0 && (
                    <>
                      <h4>Detected test commands</h4>
                      <ul>{inspection.test_commands.map((command) => <li key={command}><code>{command}</code></li>)}</ul>
                    </>
                  )}
                  <p className="queued-explanation">Inspection is read-only. Repository code and scripts are never run.</p>
                </section>
              )}
              {selectedTask.status === "planning" && !plan && <p className="queued-explanation">Planning is in progress. No code is being executed.</p>}
              {plan && <div className="generated-plan">
                <h4>Plan summary</h4>
                <p>{plan.summary}</p>
                {plan.requirements.length > 0 && <><h4>Requirements</h4><ul>{plan.requirements.map((item, index) => <li key={`requirement-${index}`}>{item}</li>)}</ul></>}
                {plan.repository_facts.length > 0 && <><h4>Confirmed repository facts</h4><ul>{plan.repository_facts.map((item, index) => <li key={`fact-${index}`}>{item.fact}<small>Evidence: “{item.evidence}”</small></li>)}</ul></>}
                {plan.assumptions.length > 0 && <><h4>Assumptions</h4><ul>{plan.assumptions.map((item, index) => <li key={`assumption-${index}`}>{item}</li>)}</ul></>}
                {plan.files_likely_affected.length > 0 && <><h4>Likely files</h4><ul>{plan.files_likely_affected.map((item) => <li key={`${item.path}-${item.basis}`}><code>{item.path}</code> — {item.reason}<small>Based on {item.basis.replace("_", " ")} evidence: “{item.evidence}”</small></li>)}</ul></>}
                <h4>Implementation steps</h4>
                <ol>{plan.implementation_steps.map((item) => <li key={item.order}>{item.action}</li>)}</ol>
                {plan.potential_risks.length > 0 && <><h4>Potential risks</h4><ul>{plan.potential_risks.map((item, index) => <li key={`risk-${index}`}>{item}</li>)}</ul></>}
                <h4>Verification strategy</h4>
                <ul>{plan.verification_strategy.map((item, index) => <li key={`verify-${index}`}>{item}</li>)}</ul>
                {plan.clarifying_questions.length > 0 && <><h4>Clarifying questions</h4><ul>{plan.clarifying_questions.map((item, index) => <li key={`question-${index}`}>{item}</li>)}</ul></>}
                <p className="queued-explanation">This is a plan only. FORG has not modified files or run verification.</p>
              </div>}
            </>
          ) : (
            <div className="task-detail-empty"><h3>Task details</h3><p>{detailLoading ? "Loading task details…" : detailError ?? "Select a task to review its request and current state."}</p></div>
          )}
        </aside>
      </div>
      {successMessage && <p className="task-feedback success" role="status">{successMessage}</p>}
      {deleteConfirmation && (
        <div className="confirm-backdrop">
          <section
            className="delete-confirmation"
            role="alertdialog"
            aria-modal="true"
            aria-labelledby="delete-confirmation-title"
            aria-describedby="delete-confirmation-copy"
          >
            <div className="eyebrow">TASK HISTORY</div>
            <h3 id="delete-confirmation-title">
              {deleteConfirmation.kind === "task" ? "Delete this task?" : "Clear task history?"}
            </h3>
            <p id="delete-confirmation-copy">
              {deleteConfirmation.kind === "task"
                ? "This permanently deletes the selected historical task and its task-owned records. Repository indexes and files are not affected."
                : "All completed, failed, and cancelled tasks will be permanently deleted. Active tasks will remain untouched."}
            </p>
            <div className="delete-confirmation-actions">
              <button
                type="button"
                className="cancel-task"
                disabled={deleting}
                onClick={() => setDeleteConfirmation(null)}
              >
                Keep history
              </button>
              <button
                type="button"
                className="confirm-delete"
                disabled={deleting}
                onClick={() => void handleConfirmDeletion()}
              >
                {deleting ? "Deleting…" : deleteConfirmation.kind === "task" ? "Delete task" : "Clear history"}
              </button>
            </div>
          </section>
        </div>
      )}
    </section>
  );
}
