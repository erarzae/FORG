"use client";

import { useEffect, useState } from "react";
import { type GitHubResult, reportGitHubResult } from "@/lib/github-window";

const messages: Record<GitHubResult, string> = {
  connected: "GitHub is connected.",
  installed: "Repository access was updated.",
  cancelled: "GitHub was not connected.",
  failed: "GitHub could not be connected. Try again from FORG.",
};

/** The end of a visit to GitHub. It also serves as the App's setup URL. */
export default function GitHubDone() {
  const [message, setMessage] = useState("Returning to FORG…");

  useEffect(() => {
    // GitHub adds an installation ID here. Anyone could change it, so it is not used.
    const value = new URLSearchParams(window.location.search).get("result") ?? "installed";
    const result: GitHubResult = Object.hasOwn(messages, value) ? (value as GitHubResult) : "failed";
    if (!reportGitHubResult(result)) setMessage(`${messages[result]} You can close this window.`);
  }, []);

  return (
    <main className="sign-in">
      <div className="sign-in-panel">
        <h1>FORG</h1>
        <p role="status">{message}</p>
        <a className="text-link" href="/">Open FORG</a>
      </div>
    </main>
  );
}
