import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TaskWorkspace } from "@/components/task-workspace";
import type { Consent, ForgTask, Repository } from "@/lib/api/client";

const API = "/api/v1";
const health = { connection: "connected" as const, error: null, agentRuntime: null, planner: null };
let consent: Consent | null;
let repositories: Repository[];
let tasks: ForgTask[];
let sent: string[];
let refusals: { status: number; detail: string; reason: string }[];

function repository(id: string, changes: Partial<Repository> = {}): Repository {
  return { id, display_name: id, source_type: "zip", owner: null, name: null,
    selected_branch: null, commit_sha: null, ...changes };
}
function task(id: string, repositoryId: string | null): ForgTask {
  const time = "2026-05-01T12:00:00Z";
  return { id, description: `Task ${id}`, status: "queued", created_at: time, updated_at: time,
    error: null, repository_id: repositoryId };
}
async function settle() {
  for (let i = 0; i < 4; i += 1) await act(async () => { await new Promise((done) => setTimeout(done)); });
}
async function open() {
  render(<TaskWorkspace health={health} />);
  await settle();
}
async function click(element: HTMLElement) {
  fireEvent.click(element);
  await settle();
}
const button = (name: string | RegExp) => screen.getByRole("button", { name });
const dialog = () => within(screen.getByRole("alertdialog"));

beforeEach(() => {
  consent = { version: 1, text: "Gemini, Pinecone and Fly.io Sprites.", accepted_at: "2026-05-01T12:00:00Z" };
  repositories = [repository("shop"), repository("site")];
  tasks = [task("a", "shop"), task("b", "site")];
  sent = [];
  refusals = [];
  vi.stubGlobal("fetch", async (input: string, init?: RequestInit) => {
    const url = new URL(input, "http://forg.test");
    const method = init?.method ?? "GET";
    const reply = (body: unknown, status = 200, reason?: string) => ({
      ok: status < 400, status, headers: new Headers(reason ? { "X-FORG-Reason": reason } : {}),
      json: async () => body,
    });
    if (method !== "GET") {
      sent.push(`${method} ${url.pathname}${url.search}${init?.body ? ` ${String(init.body)}` : ""}`);
      const refused = refusals.shift();
      if (refused) return reply({ detail: refused.detail }, refused.status, refused.reason);
    }
    if (url.pathname === `${API}/me/consent` && consent) {
      if (method === "PUT") consent = { ...consent, accepted_at: "2026-05-02T12:00:00Z" };
      if (method === "DELETE") {
        consent = { ...consent, accepted_at: null };
        return reply(undefined, 204);
      }
      return reply(consent);
    }
    if (method === "DELETE" && url.pathname.startsWith(`${API}/repositories/`)) {
      const id = url.pathname.split("/").pop();
      const before = tasks.length;
      repositories = repositories.filter((item) => item.id !== id);
      tasks = tasks.filter((item) => item.repository_id !== id);
      return reply({ deleted_tasks: before - tasks.length });
    }
    if (url.pathname === `${API}/repositories`) return reply({ items: repositories });
    if (url.pathname === `${API}/tasks`) return reply({ items: tasks, total: tasks.length });
    const single = tasks.find((item) => url.pathname === `${API}/tasks/${item.id}`);
    return single ? reply(single) : reply({ detail: "Not found." }, 404);
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("consent", () => {
  it("shows the text of the API and records the version that was shown", async () => {
    consent = { ...consent!, accepted_at: null };
    await open();
    const asked = within(screen.getByRole("region", { name: "Before you add a repository" }));
    expect(asked.getByText(consent.text)).toBeInTheDocument();
    expect(sent).toEqual([]);
    await click(asked.getByRole("button", { name: "I agree" }));
    expect(sent).toEqual([`PUT ${API}/me/consent {"version":1}`]);
    expect(screen.queryByRole("region", { name: "Before you add a repository" })).toBeNull();
    expect(screen.getByRole("region", { name: "Data processing" })).toBeInTheDocument();
  });

  it("shows a text that changed meanwhile, without agreeing to it", async () => {
    consent = { ...consent!, accepted_at: null };
    await open();
    consent = { version: 2, text: "A new provider.", accepted_at: null };
    refusals = [{ status: 409, detail: "This text has changed.", reason: "consent_changed" }];
    await click(button("I agree"));
    expect(screen.getByRole("alert")).toHaveTextContent("This text has changed.");
    expect(screen.getByText("A new provider.")).toBeInTheDocument();
    expect(consent.accepted_at).toBeNull();
  });

  it("is withdrawn only after a confirmation", async () => {
    await open();
    await click(button("Withdraw agreement"));
    expect(sent).toEqual([]);
    expect(screen.getByText(/This deletes nothing/)).toBeInTheDocument();
    await click(button("Withdraw"));
    expect(sent).toEqual([`DELETE ${API}/me/consent`]);
    expect(button("I agree")).toBeInTheDocument();
  });

  it("claims nothing if the answer is unknown", async () => {
    consent = null;
    await open();
    expect(screen.queryByText("agreed")).toBeNull();
    expect(screen.queryByRole("button", { name: "I agree" })).toBeNull();
  });
});

describe("deleting a repository", () => {
  it("names the tasks that go with it, and deletes only after a confirmation", async () => {
    await open();
    await click(button("Open Task a"));
    await click(button("Delete shop"));
    expect(dialog().getByText(/the 1 task that used it/)).toHaveTextContent(/GitHub is not changed/);
    await click(dialog().getByRole("button", { name: "Keep repository" }));
    expect(sent).toEqual([]);
    await click(button("Delete shop"));
    await click(dialog().getByRole("button", { name: "Delete repository and 1 task" }));
    expect(sent).toEqual([`DELETE ${API}/repositories/shop?include_tasks=true`]);
    expect(screen.queryByRole("alertdialog")).toBeNull();
    expect(screen.getByText("Repository and 1 task deleted from FORG.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Open Task a" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Delete shop" })).toBeNull();
    expect(button("Delete site")).toBeInTheDocument();
  });

  it("does not ask for tasks to be deleted that it did not mention", async () => {
    tasks = [];
    await open();
    await click(button("Delete shop"));
    refusals = [{ status: 409, detail: "2 of your tasks use this repository.", reason: "repository_in_use" }];
    await click(dialog().getByRole("button", { name: "Delete repository" }));
    expect(sent).toEqual([`DELETE ${API}/repositories/shop?include_tasks=false`]);
    expect(dialog().getByRole("alert")).toHaveTextContent("2 of your tasks use this repository.");
  });

  it("keeps an unfinished deletion visible, and continues it", async () => {
    await open();
    await click(button("Delete shop"));
    refusals = [{ status: 503, detail: "The index could not be deleted. Try again.", reason: "repository_deletion_incomplete" }];
    repositories = [repository("shop", { deletion_requested_at: "2026-05-02T12:00:00Z" }), repository("site")];
    await click(dialog().getByRole("button", { name: /Delete repository/ }));
    expect(dialog().getByRole("alert")).toHaveTextContent("Try again");
    expect(dialog().getByText("Finish deleting this repository?")).toBeInTheDocument();
    await click(dialog().getByRole("button", { name: "Close" }));
    expect(screen.getByText("Deletion is not finished")).toBeInTheDocument();
    await click(button("Finish deleting shop"));
    await click(dialog().getByRole("button", { name: /Delete repository/ }));
    expect(screen.queryByText("Deletion is not finished")).toBeNull();
    expect(sent).toHaveLength(2);
  });

  it("reaches every saved repository", async () => {
    repositories = Array.from({ length: 9 }, (_, index) => repository(`r${index}`));
    await open();
    expect(screen.queryByRole("button", { name: "Delete r8" })).toBeNull();
    await click(button("Show all"));
    expect(button("Delete r8")).toBeInTheDocument();
  });
});
