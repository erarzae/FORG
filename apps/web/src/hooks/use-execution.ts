"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import {
  getExecutionStatus,
  getLatestExecution,
  requestConnectivityCheck,
  type ExecutionStatus,
  type TaskExecution,
} from "@/lib/api/client";

const ACTIVE_POLL_MS = 1_500;
// For a sandbox that is still being deleted, or a run that nothing is working on.
const IDLE_POLL_MS = 5_000;
const FINAL_SANDBOX_STATES = new Set(["deleted", "create_failed", "abandoned"]);

/** Whether the backend accepts execution requests. Null while that is unknown. */
export function useExecutionStatus(connected: boolean): ExecutionStatus | null {
  const [status, setStatus] = useState<ExecutionStatus | null>(null);

  useEffect(() => {
    setStatus(null);
    if (!connected) return;
    const controller = new AbortController();
    getExecutionStatus(controller.signal)
      .then((result) => {
        if (!controller.signal.aborted) setStatus(result);
      })
      .catch(() => {
        // Unknown is shown as unknown, never as ready.
      });
    return () => controller.abort();
  }, [connected]);

  return status;
}

function pollDelay(execution: TaskExecution | null): number | null {
  if (!execution) return null;
  if (execution.active) return execution.interrupted ? IDLE_POLL_MS : ACTIVE_POLL_MS;
  const sandbox = execution.sandbox_state;
  return sandbox && !FINAL_SANDBOX_STATES.has(sandbox) ? IDLE_POLL_MS : null;
}

export function newKey(): string {
  // crypto.randomUUID is missing on pages served over plain HTTP to another device.
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
}

type State = {
  taskId: string | null;
  execution: TaskExecution | null;
  requesting: boolean;
  error: string | null;
};

/** The task's newest execution as the backend reports it, followed until it is over. */
export function useTaskExecution(taskId: string | null) {
  const [state, setState] = useState<State>({
    taskId: null,
    execution: null,
    requesting: false,
    error: null,
  });
  const currentTask = useRef(taskId);
  currentTask.current = taskId;
  // A read that began before a request must not replace that request's answer.
  const requests = useRef(0);
  // Nothing about one task is ever shown under another.
  const shown = state.taskId === taskId ? state : null;
  const execution = shown?.execution ?? null;
  const [polls, setPolls] = useState(0);

  useEffect(() => {
    if (!taskId) return;
    const controller = new AbortController();
    const before = requests.current;
    getLatestExecution(taskId, controller.signal)
      .then((result) => {
        if (controller.signal.aborted || requests.current !== before) return;
        setState((current) => ({
          taskId,
          execution: result,
          requesting: current.taskId === taskId && current.requesting,
          error: null,
        }));
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted || requests.current !== before) return;
        setState((current) => ({
          taskId,
          execution: current.taskId === taskId ? current.execution : null,
          requesting: current.taskId === taskId && current.requesting,
          error: error instanceof Error ? error.message : "The execution could not be loaded.",
        }));
      });
    return () => controller.abort();
  }, [taskId, polls]);

  const delay = pollDelay(execution);
  useEffect(() => {
    if (delay === null) return;
    const timer = window.setTimeout(() => setPolls((count) => count + 1), delay);
    return () => window.clearTimeout(timer);
    // `state` changes with every answer, which schedules the next poll.
  }, [delay, state]);

  // Kept after a failure: the answer may be lost although the execution was started.
  const key = useRef<{ taskId: string; value: string } | null>(null);
  const request = useCallback(async () => {
    if (!taskId) return;
    requests.current += 1;
    if (key.current?.taskId !== taskId) key.current = { taskId, value: newKey() };
    setState((current) => ({
      taskId,
      execution: current.taskId === taskId ? current.execution : null,
      requesting: true,
      error: null,
    }));
    try {
      const sent = key.current;
      const result = await requestConnectivityCheck(taskId, sent.value);
      if (key.current === sent) key.current = null;
      if (currentTask.current !== taskId) return;
      setState({ taskId, execution: result, requesting: false, error: null });
    } catch (error) {
      if (currentTask.current !== taskId) return;
      setState((current) => ({
        ...current,
        requesting: false,
        error: error instanceof Error ? error.message : "The check could not be requested.",
      }));
    }
  }, [taskId]);

  /** Shows an execution that something else started or stopped, and follows it. */
  const show = useCallback((result: TaskExecution) => {
    if (currentTask.current !== result.task_id) return;
    requests.current += 1;
    setState({ taskId: result.task_id, execution: result, requesting: false, error: null });
  }, []);

  return {
    show,
    execution,
    requesting: shown?.requesting ?? false,
    error: shown?.error ?? null,
    request,
  };
}
