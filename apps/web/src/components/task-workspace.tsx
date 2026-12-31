"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { ConsentPanel, ConsentRequest } from "@/components/consent-panel";
import { ActivityPanel, SystemPanel, WorkspacePanel } from "@/components/overview-panels";
import { RepositoryProjects } from "@/components/repository-projects";
import { ExecutionPanel, executionStage } from "@/components/execution-panel";
import { RepositoryPanel } from "@/components/repository-panel";
import { type AfterSaving, TaskComposer } from "@/components/task-composer";
import { RetrievalEvidence, retrievalLabels } from "@/components/retrieval-evidence";
import {
  canDelete,
  formatTimestamp,
  mayHavePlan,
  TaskStages,
  TaskStatusBadge,
  taskTitle,
  terminalStatuses,
} from "@/components/task-status";
import type { ApiHealthState } from "@/hooks/use-api-health";
import { useConsent } from "@/hooks/use-consent";
import { useTaskExecution } from "@/hooks/use-execution";
import { useTasks } from "@/hooks/use-tasks";
import {
  getTask,
  getTaskPlan,
  getTaskRepositoryInspection,
  inspectTaskRepository,
  startTaskPlanning,
  type ExecutionStatus,
  type ForgTask,
  type Repository,
  type RepositoryInspection,
  type TaskPlanResponse,
} from "@/lib/api/client";

type DeleteConfirmation =
  | { kind: "task"; task: ForgTask }
  | { kind: "selection"; tasks: ForgTask[] }
  | { kind: "history" }
  | null;

function countTasks(count: number): string {
  return count === 1 ? "1 task" : `${count} tasks`;
}

function confirmationText(confirmation: NonNullable<DeleteConfirmation>) {
  switch (confirmation.kind) {
    case "task":
      return {
        title: "Delete this task?",
        copy: "This permanently deletes the task with its plan and other task-owned records. Repository indexes and files are not affected.",
        keep: "Keep task",
        confirm: "Delete task",
      };
    case "selection":
      return {
        title: `Delete ${countTasks(confirmation.tasks.length)}?`,
        copy: "This permanently deletes the selected tasks with their plans and other task-owned records. Repository indexes and files are not affected. Tasks that are still being worked on are kept.",
        keep: "Keep tasks",
        confirm: `Delete ${countTasks(confirmation.tasks.length)}`,
      };
    case "history":
      return {
        title: "Clear task history?",
        copy: "All completed, failed, and cancelled tasks will be permanently deleted. Active tasks will remain untouched.",
        keep: "Keep history",
        confirm: "Clear history",
      };
  }
}

const UNKNOWN_HEALTH: ApiHealthState = {
  connection: "checking",
  error: null,
  agentRuntime: null,
  planner: null,
};

export function TaskWorkspace({
  health = UNKNOWN_HEALTH,
  executionStatus = null,
}: {
  health?: ApiHealthState;
  executionStatus?: ExecutionStatus | null;
}) {
  const { tasks, loading, error, submit, cancel, refresh, remove, removeMany, clearHistory } =
    useTasks();
  const [selectedTaskId, setSelectedTaskId] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [submissionMessage, setSubmissionMessage] = useState<string | null>(null);
  const [selectedTask, setSelectedTask] = useState<ForgTask | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [planResult, setPlanResult] = useState<TaskPlanResponse | null>(null);
  const [planningTaskId, setPlanningTaskId] = useState<string | null>(null);
  const planning = planningTaskId !== null;
  const [inspection, setInspection] = useState<RepositoryInspection | null>(null);
  const [inspecting, setInspecting] = useState(false);
  const [repositoryBusy, setRepositoryBusy] = useState(false);
  const [deleteConfirmation, setDeleteConfirmation] = useState<DeleteConfirmation>(null);
  const [deleting, setDeleting] = useState(false);
  const [successMessage, setSuccessMessage] = useState<string | null>(null);
  const [selecting, setSelecting] = useState(false);
  const [checkedIds, setCheckedIds] = useState<ReadonlySet<string>>(new Set());
  // A slow answer for one task must never be shown under another.
  const shownPlan = planResult?.task_id === selectedTask?.id ? planResult : null;
  const plan = shownPlan?.plan ?? null;
  // Indexing can outlive the selection, so its inspection may belong to another task.
  const selectedId = useRef(selectedTaskId);
  selectedId.current = selectedTaskId;
  const handleInspected = useCallback((taskId: string, result: RepositoryInspection) => {
    if (selectedId.current === taskId) setInspection(result);
  }, []);
  const consent = useConsent(health.connection === "connected");
  const [deletedRepositoryId, setDeletedRepositoryId] = useState<string | null>(null);
  const run = useTaskExecution(selectedTask?.id ?? null);
  // The backend moves the task on together with its execution, so read both again.
  const runVersion =
    run.execution?.kind === "coding" ? `${run.execution.id},${run.execution.state}` : null;
  useEffect(() => {
    if (runVersion) void refresh();
  }, [runVersion, refresh]);
  const loadedTaskId = useRef<string | null>(null);
  const selectedListTask = tasks.find((task) => task.id === selectedTaskId);
  const terminalTaskCount = tasks.filter((task) => terminalStatuses.has(task.status)).length;
  const activeTaskCount = tasks.length - terminalTaskCount;
  const deletableTasks = tasks.filter((task) => canDelete(task) && task.id !== planningTaskId);
  const checkedTasks = deletableTasks.filter((task) => checkedIds.has(task.id));
  const confirmation = deleteConfirmation && confirmationText(deleteConfirmation);

  useEffect(() => {
    if (!selectedTaskId) {
      loadedTaskId.current = null;
      setSelectedTask(null);
      // The last request was aborted, so it will not reset these itself.
      setDetailLoading(false);
      setDetailError(null);
      return;
    }

    const controller = new AbortController();
    setDetailLoading(true);
    setDetailError(null);
    // A new status of the same task leaves its plan on the screen until it is read again.
    if (loadedTaskId.current !== selectedTaskId) {
      setPlanResult(null);
      setInspection(null);
    }
    loadedTaskId.current = selectedTaskId;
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
        if (mayHavePlan(task.status)) {
          void getTaskPlan(task.id)
            .then((result) => {
              if (!controller.signal.aborted) setPlanResult(result);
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
    setPlanningTaskId(task.id);
    setActionError(null);
    setPlanResult(null);
    try {
      // Without an inspection, the plan would not be based on the repository's files.
      if (task.repository_id && !(selectedTask?.id === task.id && inspection)) {
        await inspectTaskRepository(task.id);
      }
      const result = await startTaskPlanning(task.id);
      setPlanResult(result);
      setSubmissionMessage("Planned, not executed. FORG changed no files and ran no code.");
      await refresh();
    } catch (planningError) {
      setActionError(
        planningError instanceof Error
          ? planningError.message
          : "FORG could not create a plan.",
      );
      setSubmissionMessage(null);
      try {
        const updatedTask = await getTask(task.id);
        if (selectedTaskId === task.id) setSelectedTask(updatedTask);
      } catch {
        // Keep the original planning failure visible if task refresh also fails.
      }
      await refresh();
    } finally {
      setPlanningTaskId(null);
    }
  }

  async function handleRepositoryAttached(taskId: string) {
    const updated = await getTask(taskId);
    setSelectedTask((current) => (current?.id === taskId ? updated : current));
    await refresh();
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

  async function handleSubmit(
    description: string,
    repository: Repository | null,
    next: AfterSaving,
  ) {
    setActionError(null);
    setSuccessMessage(null);
    setSubmissionMessage(null);
    const task = await submit(description, repository?.id);
    setSelectedTaskId(task.id);
    if (next === "index") {
      setSubmissionMessage("Task saved in the queue so its repository can be indexed. It has not been planned.");
    } else if (next === "queue") {
      setSubmissionMessage("Task saved in the queue. Nothing runs automatically.");
    } else if (planning) {
      setSubmissionMessage("Task saved in the queue. Another plan is still being made, so start this one afterwards.");
    } else {
      setSubmissionMessage("Task saved. FORG is making a plan.");
      // The task exists now, so the composer is free again.
      void handlePlan(task);
    }
    return task;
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

  function toggleChecked(taskId: string) {
    setCheckedIds((current) => {
      const next = new Set(current);
      if (!next.delete(taskId)) next.add(taskId);
      return next;
    });
  }

  function stopSelecting() {
    setSelecting(false);
    setCheckedIds(new Set());
  }

  async function handleConfirmDeletion() {
    if (!deleteConfirmation || deleting) return;
    setDeleting(true);
    setActionError(null);
    setSuccessMessage(null);
    setSubmissionMessage(null);
    try {
      if (deleteConfirmation.kind === "task") {
        const { task } = deleteConfirmation;
        await remove(task.id);
        if (selectedTaskId === task.id) setSelectedTaskId(null);
        setSuccessMessage("Task deleted.");
      } else if (deleteConfirmation.kind === "selection") {
        const { deleted, kept } = await removeMany(
          deleteConfirmation.tasks.map((task) => task.id),
        );
        if (selectedTaskId && deleted.includes(selectedTaskId)) setSelectedTaskId(null);
        if (deleted.length > 0) setSuccessMessage(`${countTasks(deleted.length)} deleted.`);
        if (kept.length > 0) {
          const reasons = Array.from(new Set(kept.map((item) => item.reason))).join(" ");
          setActionError(`${countTasks(kept.length)} not deleted. ${reasons}`);
        }
        stopSelecting();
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
    } catch (deletionError) {
      setActionError(
        deletionError instanceof Error
          ? deletionError.message
          : "Task history could not be deleted.",
      );
    } finally {
      // Also after a failure: the dialog would cover the message.
      setDeleteConfirmation(null);
      setDeleting(false);
    }
  }

  function handleRepositoryDeleted(repositoryId: string, deletedTasks: number) {
    setDeletedRepositoryId(repositoryId);
    if (selectedTask?.repository_id === repositoryId) setSelectedTaskId(null);
    setActionError(null);
    setSubmissionMessage(null);
    setSuccessMessage(
      deletedTasks > 0
        ? `Repository and ${countTasks(deletedTasks)} deleted from FORG.`
        : "Repository deleted from FORG.",
    );
    void refresh();
  }

  return (
    <div className="workstation">
      <ConsentRequest state={consent} />
      <TaskComposer
        deletedRepositoryId={deletedRepositoryId}
        onSubmit={handleSubmit}
        tasks={tasks}
        tasksLoading={loading}
        indexingTaskId={repositoryBusy ? selectedTask?.id ?? null : null}
        onInspected={handleInspected}
      />
      {submissionMessage && <p className="task-feedback success" role="status">{submissionMessage}</p>}
      {successMessage && <p className="task-feedback success" role="status">{successMessage}</p>}
      {(error || actionError) && <p className="task-feedback failure" role="alert">{actionError ?? error}</p>}

      <div className="workstation-grid">
        <section className="panel task-history" id="tasks" aria-label="Task history">
          <header className="panel-bar">
            <h2>Tasks</h2>
            <span>{activeTaskCount} active</span>
            <button
              type="button"
              className="clear-history"
              aria-pressed={selecting}
              disabled={(tasks.length === 0 && !selecting) || deleting}
              onClick={() => (selecting ? stopSelecting() : setSelecting(true))}
            >
              {selecting ? "Done" : "Select"}
            </button>
            <button
              type="button"
              className="clear-history"
              disabled={terminalTaskCount === 0 || deleting}
              onClick={() => setDeleteConfirmation({ kind: "history" })}
            >
              {deleting && deleteConfirmation?.kind === "history" ? "Clearing…" : "Clear history"}
            </button>
          </header>
          {selecting && (
            <div className="selection-bar">
              <label>
                <input
                  type="checkbox"
                  checked={deletableTasks.length > 0 && checkedTasks.length === deletableTasks.length}
                  disabled={deletableTasks.length === 0 || deleting}
                  onChange={(event) =>
                    setCheckedIds(
                      new Set(event.target.checked ? deletableTasks.map((task) => task.id) : []),
                    )
                  }
                />
                Select all
              </label>
              <span>{checkedTasks.length} selected</span>
              <button
                type="button"
                className="confirm-delete"
                disabled={checkedTasks.length === 0 || deleting}
                onClick={() => setDeleteConfirmation({ kind: "selection", tasks: checkedTasks })}
              >
                Delete selected
              </button>
            </div>
          )}
          {loading && tasks.length === 0 ? (
            <p className="panel-empty">Loading tasks…</p>
          ) : tasks.length === 0 ? (
            <p className="panel-empty">No tasks have been submitted yet.</p>
          ) : (
            <ul className="task-list">
              {tasks.map((task) => (
                <li className={`task-list-item${task.id === selectedTaskId ? " selected" : ""}`} key={task.id}>
                  {selecting && (
                    <label className="task-check">
                      <input
                        type="checkbox"
                        aria-label={`Select task: ${taskTitle(task)}`}
                        checked={checkedTasks.includes(task)}
                        disabled={!deletableTasks.includes(task) || deleting}
                        onChange={() => toggleChecked(task.id)}
                      />
                    </label>
                  )}
                  <button
                    type="button"
                    className="task-row"
                    aria-pressed={task.id === selectedTaskId}
                    onClick={() => setSelectedTaskId(task.id)}
                  >
                    <strong>{taskTitle(task)}</strong>
                    <span className="task-row-meta">
                      <TaskStatusBadge status={task.status} />
                      <small>
                        {formatTimestamp(task.created_at)}
                        {task.retrieval_status && ` · ${retrievalLabels[task.retrieval_status]}`}
                      </small>
                    </span>
                  </button>
                  <button
                    type="button"
                    className="delete-task"
                    aria-label={`Delete task: ${taskTitle(task)}`}
                    title={
                      deletableTasks.includes(task)
                        ? "Delete task"
                        : "This task is being worked on and cannot be deleted"
                    }
                    disabled={!deletableTasks.includes(task) || deleting}
                    onClick={() => setDeleteConfirmation({ kind: "task", task })}
                  >
                    <svg aria-hidden="true" viewBox="0 0 16 16">
                      <path d="M3.5 4.5h9m-8 0 .5 9h5l.5-9M6 4.5V3h4v1.5M6.5 6.5v5m3-5v5" />
                    </svg>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </section>

        <section className="panel task-detail" aria-label="Selected task details">
          <header className="panel-bar">
            <h2>Task details</h2>
            {selectedTask && <TaskStatusBadge status={selectedTask.status} />}
          </header>
          {selectedTask ? (
            <div className="panel-body">
              <p className="task-description">{selectedTask.description}</p>
              <TaskStages
                status={selectedTask.status}
                planningRequested={planningTaskId === selectedTask.id}
                hasPlan={plan !== null}
                execution={executionStage(run.execution, executionStatus)}
              />
              <dl className="rows">
                <div><dt>Task ID</dt><dd>{selectedTask.id}</dd></div>
                <div><dt>Created</dt><dd>{formatTimestamp(selectedTask.created_at)}</dd></div>
                <div><dt>Updated</dt><dd>{formatTimestamp(selectedTask.updated_at)}</dd></div>
              </dl>
              {selectedTask.status === "queued" && (
                <p className="queued-explanation">This task is queued and persisted. FORG does not work on it by itself.</p>
              )}
              {(selectedTask.status === "queued" || selectedTask.repository_id) && (
                <RepositoryPanel
                  key={selectedTask.id}
                  task={selectedTask}
                  planning={planning}
                  onAttached={() => handleRepositoryAttached(selectedTask.id)}
                  onInspected={handleInspected}
                  onBusyChange={setRepositoryBusy}
                />
              )}
              {selectedTask.error && !plan && <p className="task-feedback failure">{selectedTask.error}</p>}
              {selectedTask.status === "queued" && (
                <div className="task-detail-actions">
                  <button className="plan-task" type="button" disabled={planning || repositoryBusy} onClick={() => void handlePlan(selectedTask)}>
                    {planning ? "Planning…" : "Generate plan"}
                  </button>
                  <button className="cancel-task" type="button" disabled={inspecting || repositoryBusy} onClick={() => void handleInspectRepository(selectedTask)}>
                    {inspecting ? "Inspecting…" : inspection ? "Refresh repository inspection" : "Inspect repository"}
                  </button>
                  <button className="cancel-task" type="button" onClick={() => void handleCancel(selectedTask)}>
                    Cancel queued task
                  </button>
                </div>
              )}
              <ExecutionPanel
                task={selectedTask}
                status={executionStatus}
                execution={run.execution}
                requesting={run.requesting}
                error={run.error}
                onRequest={() => void run.request()}
                onExecution={run.show}
              />
              {selectedTask.status === "planning" && !plan && <p className="queued-explanation">Planning is in progress. Planning runs no code.</p>}
              {plan && <div className="generated-plan">
                <RetrievalEvidence
                  status={shownPlan?.retrieval_status ?? null}
                  context={shownPlan?.context ?? null}
                />
                <h3>Plan summary</h3>
                <p>{plan.summary}</p>
                {plan.requirements.length > 0 && <><h3>Requirements</h3><ul>{plan.requirements.map((item, index) => <li key={`requirement-${index}`}>{item}</li>)}</ul></>}
                {plan.repository_facts.length > 0 && <><h3>Confirmed repository facts</h3><ul>{plan.repository_facts.map((item, index) => <li key={`fact-${index}`}>{item.fact}<small>Evidence: “{item.evidence}”</small></li>)}</ul></>}
                {plan.assumptions.length > 0 && <><h3>Assumptions</h3><ul>{plan.assumptions.map((item, index) => <li key={`assumption-${index}`}>{item}</li>)}</ul></>}
                {plan.files_likely_affected.length > 0 && <><h3>Likely files</h3><ul>{plan.files_likely_affected.map((item) => <li key={`${item.path}-${item.basis}`}><code>{item.path}</code> — {item.reason}<small>Based on {item.basis.replace("_", " ")} evidence: “{item.evidence}”</small></li>)}</ul></>}
                <h3>Implementation steps</h3>
                <ol>{plan.implementation_steps.map((item) => <li key={item.order}>{item.action}</li>)}</ol>
                {plan.potential_risks.length > 0 && <><h3>Potential risks</h3><ul>{plan.potential_risks.map((item, index) => <li key={`risk-${index}`}>{item}</li>)}</ul></>}
                <h3>Verification strategy</h3>
                <ul>{plan.verification_strategy.map((item, index) => <li key={`verify-${index}`}>{item}</li>)}</ul>
                {plan.clarifying_questions.length > 0 && <><h3>Clarifying questions</h3><ul>{plan.clarifying_questions.map((item, index) => <li key={`question-${index}`}>{item}</li>)}</ul></>}
                <p className="queued-explanation">This is the plan. It changes nothing until you approve code changes above.</p>
              </div>}
              {inspection && (
                <section className="generated-plan" aria-label="Repository inspection">
                  <h3>Repository inspection · {inspection.workspace_name}</h3>
                  <p><strong>Languages:</strong> {inspection.detected_languages.join(", ") || "Not detected"}</p>
                  <p><strong>Frameworks:</strong> {inspection.frameworks.join(", ") || "Not detected"}</p>
                  <p><strong>Dependency manifests:</strong> {inspection.dependency_manifests.join(", ") || "None detected"}</p>
                  {inspection.profile && <RepositoryProjects profile={inspection.profile} />}
                  <h3>Directory and file structure</h3>
                  <ul>{inspection.structure.slice(0, 80).map((path) => <li key={path}><code>{path}</code></li>)}</ul>
                  <h3>Important files</h3>
                  <ul>{inspection.important_files.map((path) => <li key={path}><code>{path}</code></li>)}</ul>
                  {inspection.test_commands.length > 0 && (
                    <>
                      <h3>Detected test commands</h3>
                      <ul>{inspection.test_commands.map((command) => <li key={command}><code>{command}</code></li>)}</ul>
                    </>
                  )}
                  <p className="queued-explanation">Inspection is read-only. Repository code and scripts are never run.</p>
                </section>
              )}
            </div>
          ) : detailLoading ? (
            <p className="panel-empty">Loading task details…</p>
          ) : detailError ? (
            <p className="panel-empty failure">{detailError}</p>
          ) : (
            <div className="panel-empty">
              <p>Select a task to review its request and current state.</p>
              <ol className="workflow">
                <li>Connect GitHub and select a repository. This is optional.</li>
                <li>Index the repository, so plans can search its code.</li>
                <li>Describe the task and plan it.</li>
                <li>Review the plan.</li>
                <li>Approve code changes, then review what FORG changed.</li>
              </ol>
              <p>Code changes run in a temporary sandbox and stay in FORG. Nothing is sent to GitHub.</p>
            </div>
          )}
        </section>

        <div className="overview-column">
          <SystemPanel health={health} execution={executionStatus} />
          <WorkspacePanel
            tasks={tasks}
            activeCount={activeTaskCount}
            selectedRepositoryId={selectedTask?.repository_id ?? null}
            connected={health.connection === "connected"}
            onRepositoryDeleted={handleRepositoryDeleted}
          />
          <ConsentPanel state={consent} />
          <ActivityPanel tasks={tasks} loading={loading} onOpen={setSelectedTaskId} />
        </div>
      </div>

      {deleteConfirmation && confirmation && (
        <div className="confirm-backdrop">
          <section
            className="delete-confirmation"
            role="alertdialog"
            aria-modal="true"
            aria-labelledby="delete-confirmation-title"
            aria-describedby="delete-confirmation-copy"
            onKeyDown={(event) => {
              if (event.key === "Escape" && !deleting) setDeleteConfirmation(null);
            }}
          >
            <h3 id="delete-confirmation-title">
              {confirmation.title}
            </h3>
            {deleteConfirmation.kind === "task" && (
              <p className="delete-confirmation-task">{taskTitle(deleteConfirmation.task)}</p>
            )}
            <p id="delete-confirmation-copy">
              {confirmation.copy}
            </p>
            <div className="delete-confirmation-actions">
              <button
                type="button"
                className="cancel-task"
                autoFocus
                disabled={deleting}
                onClick={() => setDeleteConfirmation(null)}
              >
                {confirmation.keep}
              </button>
              <button
                type="button"
                className="confirm-delete"
                disabled={deleting}
                onClick={() => void handleConfirmDeletion()}
              >
                {deleting ? "Deleting…" : confirmation.confirm}
              </button>
            </div>
          </section>
        </div>
      )}
    </div>
  );
}
