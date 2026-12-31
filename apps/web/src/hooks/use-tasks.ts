"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import {
  cancelTask,
  clearTaskHistory,
  createTask,
  deleteTask,
  deleteTasks,
  listTasks,
  type ForgTask,
} from "@/lib/api/client";

type TasksState = {
  tasks: ForgTask[];
  loading: boolean;
  error: string | null;
};

export function useTasks() {
  const [state, setState] = useState<TasksState>({
    tasks: [],
    loading: true,
    error: null,
  });

  const latestRequest = useRef(0);

  const refresh = useCallback(async () => {
    const request = ++latestRequest.current;
    try {
      const result = await listTasks();
      // An older answer could bring back a task that was just deleted.
      if (request !== latestRequest.current) return;
      setState((current) => ({
        ...current,
        tasks: result.items,
        loading: false,
        error: null,
      }));
    } catch (error) {
      if (request !== latestRequest.current) return;
      setState((current) => ({
        ...current,
        loading: false,
        error:
          error instanceof Error ? error.message : "Could not load task history.",
      }));
    }
  }, []);

  useEffect(() => {
    void refresh();
    const interval = window.setInterval(() => void refresh(), 5_000);
    return () => window.clearInterval(interval);
  }, [refresh]);

  const submit = useCallback(async (description: string, repositoryId?: string) => {
    const task = await createTask(description, repositoryId);
    await refresh();
    return task;
  }, [refresh]);

  const cancel = useCallback(async (taskId: string) => {
    const task = await cancelTask(taskId);
    await refresh();
    return task;
  }, [refresh]);

  const remove = useCallback(async (taskId: string) => {
    try {
      await deleteTask(taskId);
    } finally {
      await refresh();
    }
  }, [refresh]);

  const removeMany = useCallback(async (taskIds: string[]) => {
    try {
      return await deleteTasks(taskIds);
    } finally {
      await refresh();
    }
  }, [refresh]);

  const clearHistory = useCallback(async () => {
    const result = await clearTaskHistory();
    await refresh();
    return result.deleted_count;
  }, [refresh]);

  return { ...state, refresh, submit, cancel, remove, removeMany, clearHistory };
}
