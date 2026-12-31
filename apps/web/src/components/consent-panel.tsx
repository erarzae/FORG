"use client";

import { useState } from "react";
import { formatTimestamp } from "@/components/task-status";
import type { ConsentState } from "@/hooks/use-consent";

/** Asks before any repository content is processed. */
export function ConsentRequest({ state }: { state: ConsentState }) {
  const { consent, busy, error, accept } = state;
  if (!consent || consent.accepted_at) return null;
  return (
    <section className="panel consent" aria-labelledby="consent-heading">
      <header className="panel-bar">
        <h2 id="consent-heading">Before you add a repository</h2>
      </header>
      <div className="panel-body">
        <p>{consent.text}</p>
        <button
          type="button"
          className="primary-action"
          disabled={busy}
          onClick={() => void accept()}
        >
          {busy ? "Saving…" : "I agree"}
        </button>
        {error && <p className="task-feedback failure" role="alert">{error}</p>}
      </div>
    </section>
  );
}

/** Shows what was agreed to, and lets the person withdraw it. */
export function ConsentPanel({ state }: { state: ConsentState }) {
  const { consent, busy, error, withdraw } = state;
  const [confirming, setConfirming] = useState(false);
  if (!consent?.accepted_at) return null;
  return (
    <section className="panel consent" aria-labelledby="processing-heading">
      <header className="panel-bar">
        <h2 id="processing-heading">Data processing</h2>
        <span>agreed</span>
      </header>
      <div className="panel-body">
        <details>
          <summary>Agreed on {formatTimestamp(consent.accepted_at)}</summary>
          <p>{consent.text}</p>
        </details>
        {confirming ? (
          <>
            <p>
              FORG stops processing your repositories, including runs in progress, until you
              agree again. This deletes nothing. To remove content, delete the repository.
            </p>
            <button
              type="button"
              className="cancel-task"
              disabled={busy}
              onClick={() => setConfirming(false)}
            >
              Keep
            </button>{" "}
            <button
              type="button"
              className="confirm-delete"
              disabled={busy}
              onClick={() => void withdraw().then(() => setConfirming(false))}
            >
              {busy ? "Withdrawing…" : "Withdraw"}
            </button>
          </>
        ) : (
          <button type="button" className="text-action" onClick={() => setConfirming(true)}>
            Withdraw agreement
          </button>
        )}
        {error && <p className="task-feedback failure" role="alert">{error}</p>}
      </div>
    </section>
  );
}
