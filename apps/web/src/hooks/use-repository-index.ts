"use client";

import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";
import {
  ApiError,
  type ForgTask,
  getRepositoryIndex,
  inspectTaskRepository,
  startRepositoryIndex,
  type RepositoryIndex,
  type RepositoryInspection,
} from "@/lib/api/client";

export type IndexPhase = "loading" | "pending" | "indexing" | "completed" | "failed";

export type IndexState = {
  phase: IndexPhase;
  // The last finished batch. A running one counts every file as remaining.
  result: RepositoryIndex | null;
  // Files in the running batch's repository, once the backend has counted them.
  total: number | null;
  error: string | null;
};

export type InspectedHandler = (taskId: string, inspection: RepositoryInspection) => void;

const POLL_INTERVAL_MS = 1_000;
// The backend updates a running batch every few seconds, so this means it has died.
const MAX_UNCHANGED_POLLS = 120;

const LOADING: IndexState = { phase: "loading", result: null, total: null, error: null };
const NO_TASK: IndexState = { ...LOADING, phase: "pending" };

type Entry = {
  state: IndexState;
  listeners: Set<() => void>;
  // At most one operation runs at a time; aborting it stops further requests.
  operation: AbortController | null;
};

// One entry per task, shared by every component that shows it, so that they agree and
// never start two operations. It lives as long as one of them is mounted.
const entries = new Map<string, Entry>();

function update(entry: Entry, change: Partial<IndexState>) {
  entry.state = { ...entry.state, ...change };
  entry.listeners.forEach((listener) => listener());
}

function message(error: unknown): string {
  return error instanceof Error ? error.message : "Repository indexing failed.";
}

async function run(
  entry: Entry,
  work: (signal: AbortSignal) => Promise<RepositoryIndex | null>,
  onError: (error: unknown) => Partial<IndexState>,
) {
  if (entry.operation) return;
  const controller = new AbortController();
  entry.operation = controller;
  const { signal } = controller;
  try {
    const result = await work(signal);
    if (signal.aborted) return;
    update(entry, {
      phase:
        result?.status === "complete"
          ? "completed"
          : result?.status === "failed"
            ? "failed"
            : "pending",
      result,
      total: null,
      error: result?.status === "failed" ? result.error ?? "Indexing failed." : null,
    });
  } catch (error) {
    if (!signal.aborted) update(entry, { total: null, ...onError(error) });
  } finally {
    if (entry.operation === controller) entry.operation = null;
  }
}

/** Wait until the batch that is running on the backend ends. */
async function follow(
  taskId: string,
  entry: Entry,
  first: RepositoryIndex | null,
  signal: AbortSignal,
) {
  let result = first;
  let unchanged = 0;
  while (result?.status === "running" && !signal.aborted) {
    const running: RepositoryIndex = result;
    update(entry, { phase: "indexing", total: running.eligible_files, error: null });
    await new Promise((resolve) => setTimeout(resolve, POLL_INTERVAL_MS));
    if (signal.aborted) break;
    result = await getRepositoryIndex(taskId, signal);
    unchanged = result?.updated_at === running.updated_at ? unchanged + 1 : 0;
    if (unchanged >= MAX_UNCHANGED_POLLS) {
      throw new Error("Indexing stopped responding. Try again.");
    }
  }
  return result;
}

/** Read the status, and follow a batch that is already running. */
function check(taskId: string, entry: Entry) {
  return run(
    entry,
    async (signal) => follow(taskId, entry, await getRepositoryIndex(taskId, signal), signal),
    // Failing to read the status says nothing about an index that was read before.
    (error) => ({
      phase: entry.state.phase === "completed" || entry.state.phase === "pending"
        ? entry.state.phase
        : "failed",
      error: message(error),
    }),
  );
}

/** The backend handles a bounded batch per request, so repeat it until nothing is left. */
function index(taskId: string, entry: Entry, onInspected: InspectedHandler) {
  return run(
    entry,
    async (signal) => {
      const { result: earlier } = entry.state;
      update(entry, {
        phase: "indexing",
        result: earlier?.status === "partial" ? earlier : null,
        error: null,
      });
      const inspection = await inspectTaskRepository(taskId);
      if (signal.aborted) return null;
      onInspected(taskId, inspection);

      let remaining = Infinity;
      while (!signal.aborted) {
        let started: RepositoryIndex | null;
        try {
          started = await startRepositoryIndex(taskId);
        } catch (error) {
          // If this task is already being indexed, for example from another tab,
          // follow that batch instead of failing.
          if (!(error instanceof ApiError) || error.status !== 409) throw error;
          started = await getRepositoryIndex(taskId, signal);
          if (started?.status !== "running") throw error;
        }
        if (signal.aborted) return null;
        // The answer describes the batch as it started, so ask how it ended.
        const result = await follow(
          taskId, entry, await getRepositoryIndex(taskId, signal), signal,
        );
        if (result?.status !== "partial") return result;
        if (result.deferred_files >= remaining) {
          throw new Error("Indexing stopped making progress. Try again.");
        }
        remaining = result.deferred_files;
        if (!signal.aborted) update(entry, { phase: "indexing", result, error: null });
      }
      return null;
    },
    (error) => ({ phase: "failed", error: message(error) }),
  );
}

function subscribe(taskId: string, listener: () => void) {
  let entry = entries.get(taskId);
  if (!entry) {
    entry = { state: LOADING, listeners: new Set(), operation: null };
    entries.set(taskId, entry);
    void check(taskId, entry);
  }
  const shared = entry;
  shared.listeners.add(listener);
  return () => {
    shared.listeners.delete(listener);
    if (shared.listeners.size > 0) return;
    shared.operation?.abort();
    entries.delete(taskId);
  };
}

/** The state of one task's repository index, and the ways to start and reread it. */
export function useRepositoryIndex(taskId: string | null, onInspected: InspectedHandler) {
  const state = useSyncExternalStore(
    useCallback(
      (listener) => (taskId === null ? () => {} : subscribe(taskId, listener)),
      [taskId],
    ),
    () => (taskId === null ? NO_TASK : entries.get(taskId)?.state ?? LOADING),
    () => LOADING,
  );

  const start = useCallback(() => {
    const entry = taskId === null ? undefined : entries.get(taskId);
    if (taskId !== null && entry) void index(taskId, entry, onInspected);
  }, [taskId, onInspected]);

  const refresh = useCallback(() => {
    const entry = taskId === null ? undefined : entries.get(taskId);
    if (taskId !== null && entry) void check(taskId, entry);
  }, [taskId]);

  return { ...state, start, refresh };
}

/**
 * Finds the task to index a repository with. The backend starts and reports indexing per
 * task, but the index itself belongs to the snapshot, so any task with that snapshot will
 * do: the newest one with an index, or else the newest one.
 */
export function useIndexTask(
  repositoryId: string,
  tasks: ForgTask[],
  // The task that is being indexed elsewhere on the page.
  activeTaskId: string | null,
) {
  const [taskId, setTaskId] = useState<string | null>(null);
  const [searching, setSearching] = useState(true);
  const [round, setRound] = useState(0);
  const searched = useRef("");
  const ids = tasks
    .filter((task) => task.repository_id === repositoryId)
    .sort((a, b) => b.created_at.localeCompare(a.created_at))
    .map((task) => task.id)
    .join(" ");
  const known = taskId !== null && ids.split(" ").includes(taskId);
  const activeHere = activeTaskId !== null && ids.split(" ").includes(activeTaskId);

  useEffect(() => {
    const search = `${repositoryId} ${round}`;
    if (activeHere) {
      searched.current = search;
      setTaskId(activeTaskId);
      setSearching(false);
      return;
    }
    // New tasks do not change the answer while the chosen one still exists.
    if (known && searched.current === search) return;
    const controller = new AbortController();
    const { signal } = controller;
    const candidates = ids ? ids.split(" ") : [];
    const finish = (found: string | null) => {
      if (signal.aborted) return;
      searched.current = search;
      setTaskId(found);
      setSearching(false);
    };
    void (async () => {
      setSearching(true);
      for (const id of candidates) {
        try {
          if (await getRepositoryIndex(id, signal)) return finish(id);
        } catch {
          // Reading this task's status again shows the reason.
          return finish(id);
        }
        if (signal.aborted) return;
      }
      finish(candidates[0] ?? null);
    })();
    return () => controller.abort();
  }, [repositoryId, ids, known, round, activeHere, activeTaskId]);

  return {
    taskId: known ? taskId : null,
    searching,
    search: useCallback(() => setRound((current) => current + 1), []),
  };
}
