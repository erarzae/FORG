import type { ForgTask, TaskStatus } from "@/lib/api/client";

export const terminalStatuses = new Set<TaskStatus>(["completed", "failed", "cancelled"]);

/** Tasks that something is working on. The API also refuses others, such as while indexing. */
const busyStatuses = new Set<TaskStatus>(["analyzing", "executing", "testing"]);

/** Planning has begun, so a plan may exist. Its execution may have moved the task on. */
export function mayHavePlan(status: TaskStatus): boolean {
  return status !== "queued" && status !== "analyzing";
}

/** Whether another run may be approved: the task is open, or an earlier run has ended. */
export function mayRunAgain(status: TaskStatus): boolean {
  return status === "planning" || status === "completed" || status === "failed";
}

export function canDelete(task: ForgTask): boolean {
  return !busyStatuses.has(task.status);
}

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

export function formatTimestamp(value: string): string {
  return new Intl.DateTimeFormat(undefined, {
    dateStyle: "medium",
    timeStyle: "short",
  }).format(new Date(value));
}

export function taskTitle(task: ForgTask): string {
  return task.description.split("\n")[0];
}

export function TaskStatusBadge({ status }: { status: TaskStatus }) {
  return (
    <span className={`task-status status-${status}`}>
      <i />
      {statusLabels[status]}
    </span>
  );
}

export type Stage = { label: string; style: string };

function planningStage(status: TaskStatus, requested: boolean, hasPlan: boolean): Stage {
  if (hasPlan) return { label: "Plan ready", style: "status-completed" };
  if (requested) return { label: "Planning", style: "status-planning" };
  switch (status) {
    case "queued":
      return { label: "Not started", style: "status-queued" };
    case "analyzing":
    case "planning":
    case "failed":
    case "cancelled":
      return { label: statusLabels[status], style: `status-${status}` };
    default:
      return { label: "Finished", style: "status-completed" };
  }
}

/** Planning and execution are separate: a finished plan never means that code ran. */
export function TaskStages({
  status,
  planningRequested,
  hasPlan,
  execution,
}: {
  status: TaskStatus;
  planningRequested: boolean;
  hasPlan: boolean;
  execution: Stage;
}) {
  const stages = [
    { name: "Planning", ...planningStage(status, planningRequested, hasPlan) },
    { name: "Execution", ...execution },
  ];
  return (
    <dl className="rows task-stages">
      {stages.map((stage) => (
        <div key={stage.name}>
          <dt>{stage.name}</dt>
          <dd className={`state ${stage.style}`}>{stage.label}</dd>
        </div>
      ))}
    </dl>
  );
}
