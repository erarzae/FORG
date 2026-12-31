"use client";

import { useCallback, useEffect, useState } from "react";
import { type Consent, getConsent, giveConsent, withdrawConsent } from "@/lib/api/client";

export type ConsentState = {
  consent: Consent | null;
  busy: boolean;
  error: string | null;
  accept: () => Promise<void>;
  withdraw: () => Promise<void>;
};

/** Whether the person agreed to how repository content is processed. The API enforces it. */
export function useConsent(connected: boolean): ConsentState {
  const [consent, setConsent] = useState<Consent | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!connected) return;
    const controller = new AbortController();
    getConsent(controller.signal)
      .then((result) => {
        if (!controller.signal.aborted) setConsent(result);
      })
      .catch(() => {
        // Asked again when the API comes back. Until then, the API refuses by itself.
      });
    return () => controller.abort();
  }, [connected]);

  const change = useCallback(async (action: () => Promise<unknown>) => {
    setBusy(true);
    setError(null);
    try {
      await action();
    } catch (changeError) {
      setError(
        changeError instanceof Error ? changeError.message : "Your answer could not be saved.",
      );
    }
    try {
      // Also after a failure: the text may have changed.
      setConsent(await getConsent());
    } catch {
      // The last known answer stays visible.
    } finally {
      setBusy(false);
    }
  }, []);

  const version = consent?.version;
  const accept = useCallback(async () => {
    if (version !== undefined) await change(() => giveConsent(version));
  }, [change, version]);
  const withdraw = useCallback(() => change(withdrawConsent), [change]);

  return { consent, busy, error, accept, withdraw };
}
