"use client";

import { useCallback, useEffect, useState } from "react";
import {
  cancelTask,
  clearTaskHistory,
  createTask,
  deleteTask,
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

  const refresh = useCallback(async () => {
    try {
      const result = await listTasks();
      setState((current) => ({
        ...current,
        tasks: result.items,
        loading: false,
        error: null,
      }));
    } catch (error) {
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

  const submit = useCallback(async (description: string) => {
    const task = await createTask(description);
    await refresh();
    return task;
  }, [refresh]);

  const cancel = useCallback(async (taskId: string) => {
    const task = await cancelTask(taskId);
    await refresh();
    return task;
  }, [refresh]);

  const remove = useCallback(async (taskId: string) => {
    await deleteTask(taskId);
    await refresh();
  }, [refresh]);

  const clearHistory = useCallback(async () => {
    const result = await clearTaskHistory();
    await refresh();
    return result.deleted_count;
  }, [refresh]);

  return { ...state, refresh, submit, cancel, remove, clearHistory };
}
