import type { Repository } from "@/lib/api/client";

/*
 * GitHub normally opens in a small window, which reports back and closes. If the browser
 * blocks that window, this tab goes to GitHub instead and the draft waits in its storage.
 */

export type GitHubResult = "connected" | "installed" | "cancelled" | "failed";
export type Draft = { description: string; repository: Repository | null };

const CHANNEL = "forg-github";
const DRAFT = "forg:composer-draft";

export function isGitHubUrl(url: string): boolean {
  try {
    return new URL(url).origin === "https://github.com";
  } catch {
    return false;
  }
}

export function openGitHubWindow(): Window | null {
  return window.open("about:blank", CHANNEL, "popup,width=1020,height=760");
}

export function onGitHubResult(listener: (result: GitHubResult) => void): () => void {
  if (typeof BroadcastChannel === "undefined") return () => {};
  const channel = new BroadcastChannel(CHANNEL);
  channel.onmessage = (event: MessageEvent<GitHubResult>) => listener(event.data);
  return () => channel.close();
}

export function keepDraft(draft: Draft): void {
  try {
    sessionStorage.setItem(DRAFT, JSON.stringify(draft));
  } catch {
    // Storage is off. Only the draft is lost.
  }
}

/** Returns the draft once, with what happened on GitHub. */
export function takeDraft(): (Draft & { result?: GitHubResult }) | null {
  try {
    const stored = sessionStorage.getItem(DRAFT);
    sessionStorage.removeItem(DRAFT);
    return stored ? JSON.parse(stored) : null;
  } catch {
    return null;
  }
}

/** Runs on the page that GitHub's visit ends on. Returns false if it must stay open. */
export function reportGitHubResult(result: GitHubResult): boolean {
  const draft = takeDraft();
  if (draft) {
    try {
      sessionStorage.setItem(DRAFT, JSON.stringify({ ...draft, result }));
    } catch {
      // Without storage there is no draft either.
    }
    window.location.replace("/");
    return true;
  }
  if (typeof BroadcastChannel !== "undefined") {
    const channel = new BroadcastChannel(CHANNEL);
    channel.postMessage(result);
    channel.close();
  }
  window.close();
  return false;
}
