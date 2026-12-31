import { mayRunAgain, type Stage } from "@/components/task-status";
import { CodingPanel } from "@/components/coding-panel";
import type { ExecutionStatus, ForgTask, TaskExecution } from "@/lib/api/client";

const runStages: Record<TaskExecution["state"], Stage> = {
  accepted: { label: "Queued", style: "status-queued" },
  provisioning: { label: "Provisioning", style: "status-planning" },
  preparing: { label: "Provisioning", style: "status-planning" },
  running: { label: "Running", style: "status-executing" },
  verifying: { label: "Running", style: "status-executing" },
  succeeded: { label: "Completed", style: "status-completed" },
  failed: { label: "Failed", style: "status-failed" },
  cancelling: { label: "Cancelling", style: "status-cancelled" },
  cancelled: { label: "Cancelled", style: "status-cancelled" },
  cleanup_failed: { label: "Failed", style: "status-failed" },
};

/** The backend's configuration. An unknown one is never presented as ready. */
export function configurationStage(status: ExecutionStatus | null): Stage {
  if (!status) return { label: "Unknown", style: "status-queued" };
  return status.state === "ready"
    ? { label: "Ready", style: "status-completed" }
    : { label: "Not configured", style: "status-queued" };
}

export function executionStage(
  execution: TaskExecution | null,
  status: ExecutionStatus | null,
): Stage {
  if (!execution) return configurationStage(status);
  if (execution.timed_out) return { label: "Timed out", style: "status-failed" };
  if (execution.kind === "coding" && !execution.active) {
    // The task is completed, but nobody has reviewed the changes yet.
    if (execution.state === "succeeded") {
      return { label: "Ready for review", style: "status-completed" };
    }
    if (execution.error_code === "checks_failed") {
      return { label: "Checks failed", style: "status-failed" };
    }
  }
  if (execution.interrupted) return { label: "Interrupted", style: "status-failed" };
  return runStages[execution.state];
}

const sandboxLabels: Record<NonNullable<TaskExecution["sandbox_state"]>, string> = {
  requested: "Not created yet",
  creating: "Being created",
  created: "Created",
  applying_policy: "Being locked down",
  ready: "In use",
  cleanup_pending: "Waiting to be deleted",
  deleting: "Being deleted",
  deleted: "Deleted",
  create_failed: "Not created",
  abandoned: "Not created",
};

function Output({ name, text }: { name: string; text: string }) {
  return (
    <>
      <h3 id={`execution-${name}`}>{name}</h3>
      {text ? (
        <pre className="execution-output" aria-labelledby={`execution-${name}`}>{text}</pre>
      ) : (
        <p>(empty)</p>
      )}
    </>
  );
}

export function ExecutionPanel({
  task,
  status,
  execution,
  requesting,
  error,
  onRequest,
  onExecution,
}: {
  task: ForgTask;
  status: ExecutionStatus | null;
  execution: TaskExecution | null;
  requesting: boolean;
  error: string | null;
  onRequest: () => void;
  onExecution: (execution: TaskExecution) => void;
}) {
  const stage = executionStage(execution, status);
  const working = execution !== null && execution.active && !execution.interrupted;
  const check = execution?.kind === "coding" ? null : execution;
  const eligible = task.status === "queued" || mayRunAgain(task.status);

  return (
    <section className="generated-plan" aria-label="Remote execution">
      <h3>Remote execution</h3>
      <p>
        Status:{" "}
        <span className={`state ${stage.style}`} role="status">{stage.label}</span>
      </p>
      {status?.state === "not_configured" && <p>{status.message}</p>}
      {status?.state === "ready" && !status.allowed && (
        <p>This account cannot run code.</p>
      )}
      <CodingPanel
        key={task.id}
        task={task}
        execution={execution}
        available={
          status?.state === "ready" && status.allowed && status.connected_repositories
        }
        locked={status !== null && !status.connected_repositories}
        onExecution={onExecution}
      />
      {(status?.may_check || check) && (
        <>
          <h3>Connectivity check</h3>
          <p>
            A connectivity check runs one fixed command in a temporary Fly.io Sprite and then
            deletes the Sprite. It does not work on this task. Only administrators can run it.
          </p>
        </>
      )}
      {eligible && status?.state === "ready" && status.may_check && (
        <>
          <button
            type="button"
            className="plan-task"
            disabled={working || requesting}
            onClick={onRequest}
          >
            {requesting
              ? "Requesting…"
              : check?.interrupted
                ? "Resume check"
                : check && !working
                  ? "Run check again"
                  : "Run connectivity check"}
          </button>
          {task.status === "queued" && !execution && (
            <p>This task&apos;s repository cannot be changed after a check has been requested.</p>
          )}
        </>
      )}
      {error && <p className="task-feedback failure" role="alert">{error}</p>}
      {check && (
        <>
          {check.error_message && (
            <p className="task-feedback failure">
              {check.error_message}
              {check.sandbox_code && ` Cause: ${check.sandbox_code}.`}
            </p>
          )}
          <dl className="rows">
            {check.command && (
              <div><dt>Command</dt><dd><code>{check.command}</code></dd></div>
            )}
            <div><dt>Exit code</dt><dd>{check.exit_code ?? "Not available"}</dd></div>
            {check.duration_ms !== null && (
              <div><dt>Duration</dt><dd>{check.duration_ms} ms</dd></div>
            )}
            {check.sandbox_state && (
              <div><dt>Sandbox</dt><dd>{sandboxLabels[check.sandbox_state]}</dd></div>
            )}
          </dl>
          {check.stdout !== null && <Output name="stdout" text={check.stdout} />}
          {check.stderr !== null && <Output name="stderr" text={check.stderr} />}
          {check.output_truncated && <p>The output was cut off.</p>}
        </>
      )}
    </section>
  );
}
