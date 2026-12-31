"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError } from "@/lib/api/client";
import {
  disconnectGitHub,
  getGitHubStatus,
  type GitHubRepositoryList,
  type GitHubStatus,
  listGitHubRepositories,
  startGitHubConnection,
} from "@/lib/api/github";
import {
  type GitHubResult,
  isGitHubUrl,
  onGitHubResult,
  openGitHubWindow,
} from "@/lib/github-window";

function errorText(error: unknown, fallback: string): string {
  return error instanceof Error ? error.message : fallback;
}

export function isGitHubProblem(error: unknown): boolean {
  return error instanceof ApiError && Boolean(error.reason?.startsWith("github_"));
}

/**
 * The GitHub connection and its repositories. `keepDraft` runs before this tab leaves for
 * GitHub, which happens only if the browser blocks the window.
 */
export function useGitHub(keepDraft: () => void) {
  const [status, setStatus] = useState<GitHubStatus | null>(null);
  const [list, setList] = useState<GitHubRepositoryList | null>(null);
  const [loading, setLoading] = useState(false);
  const [connecting, setConnecting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const latestList = useRef(0);
  const visiting = useRef(false);

  const refreshStatus = useCallback(async () => {
    try {
      const next = await getGitHubStatus();
      setStatus(next);
      if (next.state !== "connected") setList(null);
      return next;
    } catch {
      setStatus(null);
      setList(null);
      return null;
    }
  }, []);

  const refreshList = useCallback(async () => {
    const request = ++latestList.current;
    setLoading(true);
    setError(null);
    try {
      const next = await listGitHubRepositories();
      if (request === latestList.current) setList(next);
    } catch (listError) {
      if (request !== latestList.current) return;
      setError(errorText(listError, "Your repositories could not be loaded."));
      if (isGitHubProblem(listError)) await refreshStatus();
    } finally {
      if (request === latestList.current) setLoading(false);
    }
  }, [refreshStatus]);

  const returned = useCallback(
    async (result: GitHubResult | null) => {
      if (result === "failed") setError("GitHub could not be connected. Try again.");
      else if (result === "cancelled") setError("GitHub was not connected.");
      const next = await refreshStatus();
      if (next?.state === "connected" && result !== "failed") await refreshList();
    },
    [refreshStatus, refreshList],
  );

  useEffect(() => {
    void refreshStatus();
  }, [refreshStatus]);

  useEffect(() => {
    const stop = onGitHubResult((result) => {
      visiting.current = false;
      void returned(result);
    });
    // The window may also be closed without reporting back.
    const onFocus = () => {
      if (!visiting.current) return;
      visiting.current = false;
      void returned(null);
    };
    window.addEventListener("focus", onFocus);
    return () => {
      stop();
      window.removeEventListener("focus", onFocus);
    };
  }, [returned]);

  const visit = useCallback(
    (popup: Window | null, url: string) => {
      if (!isGitHubUrl(url)) throw new Error("FORG received an unexpected GitHub address.");
      if (popup) {
        visiting.current = true;
        popup.location.href = url;
      } else {
        keepDraft();
        window.location.assign(url);
      }
    },
    [keepDraft],
  );

  const connect = useCallback(async () => {
    // Browsers allow a window only directly after the click.
    const popup = openGitHubWindow();
    setConnecting(true);
    setError(null);
    try {
      visit(popup, (await startGitHubConnection()).authorize_url);
    } catch (connectError) {
      popup?.close();
      setError(errorText(connectError, "GitHub could not be connected."));
    } finally {
      setConnecting(false);
    }
  }, [visit]);

  const manageAccess = useCallback(() => {
    if (status?.install_url) visit(openGitHubWindow(), status.install_url);
  }, [status, visit]);

  const disconnect = useCallback(async () => {
    setError(null);
    try {
      await disconnectGitHub();
      // An answer still on its way is outdated. Refreshing the status clears the list.
      latestList.current += 1;
      setLoading(false);
      return true;
    } catch (disconnectError) {
      setError(errorText(disconnectError, "GitHub could not be disconnected."));
      return false;
    } finally {
      await refreshStatus();
    }
  }, [refreshStatus]);

  return {
    status, list, loading, connecting, error,
    refreshStatus, refreshList, returned, connect, manageAccess, disconnect,
  };
}

export type GitHub = ReturnType<typeof useGitHub>;
