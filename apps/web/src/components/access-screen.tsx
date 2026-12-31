"use client";

import Image from "next/image";
import { useState, type FormEvent } from "react";
import { redeemInvitation } from "@/lib/api/client";
import type { Access } from "@/lib/server/access";

type AccessScreenProps = {
  access: Exclude<Access, { state: "open" }>;
  email: string;
  signOut: () => Promise<void>;
};

function explanation(access: AccessScreenProps["access"]): string {
  switch (access.state) {
    case "invitation_required":
      return "FORG is invite-only. Enter the code that an administrator gave you.";
    case "suspended":
      return "This account is suspended. Your work is kept. Contact the FORG administrator.";
    case "github_required":
      return "FORG accepts only accounts that sign in with GitHub alone. Sign out, then sign in with GitHub.";
    case "unavailable":
      return access.detail;
  }
}

/** For people who are signed in but cannot use FORG. */
export function AccessScreen({ access, email, signOut }: AccessScreenProps) {
  const [code, setCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function redeem(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await redeemInvitation(code.trim());
      window.location.reload();
    } catch (problem) {
      setError(problem instanceof Error ? problem.message : "The code could not be checked.");
      setBusy(false);
    }
  }

  return (
    <main className="sign-in">
      <section className="sign-in-panel" aria-labelledby="access-title">
        <h1 className="brand" id="access-title">
          <span className="brand-mark" aria-hidden="true">
            <Image src="/forg-logo.webp" alt="" fill sizes="20px" style={{ objectFit: "contain" }} />
          </span>
          FORG
        </h1>
        <p>{explanation(access)}</p>
        {access.state === "invitation_required" && (
          <form className="repository-form" onSubmit={(event) => void redeem(event)}>
            <label htmlFor="invitation-code">Invitation code</label>
            <input
              id="invitation-code"
              value={code}
              maxLength={200}
              autoComplete="off"
              spellCheck={false}
              onChange={(event) => setCode(event.target.value)}
            />
            <button className="primary-action" type="submit" disabled={busy || !code.trim()}>
              {busy ? "Checking…" : "Use invitation"}
            </button>
          </form>
        )}
        {access.state === "unavailable" && (
          <a className="sign-in-action" href="/">Try again</a>
        )}
        {error && <p className="task-feedback failure" role="alert">{error}</p>}
        <div className="account">
          <span className="account-email" title={email}>{email}</span>
          <button className="text-action" type="button" onClick={() => void signOut()}>
            Sign out
          </button>
        </div>
      </section>
    </main>
  );
}
