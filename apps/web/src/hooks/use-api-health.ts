"use client";

import { useEffect, useState } from "react";
import { getApiHealth } from "@/lib/api/client";

export type ApiConnectionState = "checking" | "connected" | "disconnected";

type ApiHealthState = {
  connection: ApiConnectionState;
  error: string | null;
};

const CHECK_INTERVAL_MS = 15_000;
const REQUEST_TIMEOUT_MS = 5_000;

export function useApiHealth(): ApiHealthState {
  const [state, setState] = useState<ApiHealthState>({
    connection: "checking",
    error: null,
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

      setState({ connection: "checking", error: null });

      try {
        await getApiHealth(controller.signal);
        if (!controller.signal.aborted) {
          setState({ connection: "connected", error: null });
        }
      } catch (error) {
        if (timedOut) {
          setState({
            connection: "disconnected",
            error: "The FORG API health check timed out.",
          });
        } else if (!controller.signal.aborted) {
          setState({
            connection: "disconnected",
            error:
              error instanceof Error
                ? error.message
                : "Unable to reach the FORG API.",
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
