"use client";

import { useEffect, useState } from "react";
import { getApiHealth, type ApiHealth } from "@/lib/api/client";

export type ApiConnectionState = "checking" | "connected" | "disconnected";

export type ApiHealthState = {
  connection: ApiConnectionState;
  error: string | null;
  // Null while unknown.
  agentRuntime: ApiHealth["agent_runtime"] | null;
  planner: ApiHealth["planner"] | null;
};

const CHECK_INTERVAL_MS = 15_000;
const REQUEST_TIMEOUT_MS = 5_000;

export function useApiHealth(): ApiHealthState {
  const [state, setState] = useState<ApiHealthState>({
    connection: "checking",
    error: null,
    agentRuntime: null,
    planner: null,
  });

  useEffect(() => {
    let activeController: AbortController | undefined;

    async function checkHealth() {
      activeController?.abort();
      const controller = new AbortController();
      activeController = controller;
      let timedOut = false;
      const timeout = window.setTimeout(
        () => {
          timedOut = true;
          controller.abort();
        },
        REQUEST_TIMEOUT_MS,
      );

      // Keep the last result during a check, so the status does not flicker and
      // screen readers do not announce it every 15 seconds.
      try {
        const health = await getApiHealth(controller.signal);
        if (!controller.signal.aborted) {
          setState({
            connection: "connected",
            error: null,
            agentRuntime: health.agent_runtime,
            planner: health.planner,
          });
        }
      } catch (error) {
        if (timedOut) {
          setState({
            connection: "disconnected",
            error: "The FORG API health check timed out.",
            agentRuntime: null,
            planner: null,
          });
        } else if (!controller.signal.aborted) {
          setState({
            connection: "disconnected",
            error:
              error instanceof Error
                ? error.message
                : "Unable to reach the FORG API.",
            agentRuntime: null,
            planner: null,
          });
        }
      } finally {
        window.clearTimeout(timeout);
      }
    }

    void checkHealth();
    const interval = window.setInterval(
      () => void checkHealth(),
      CHECK_INTERVAL_MS,
    );

    return () => {
      window.clearInterval(interval);
      activeController?.abort();
    };
  }, []);

  return state;
}
