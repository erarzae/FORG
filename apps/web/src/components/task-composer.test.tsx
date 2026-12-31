import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import GitHubDone from "@/app/github/done/page";
import { updatedLabel } from "@/components/repository-picker";
import { TaskWorkspace } from "@/components/task-workspace";
import type { ForgTask, Repository, RepositoryIndex } from "@/lib/api/client";
import type { GitHubRepository, GitHubStatus } from "@/lib/api/github";
import { finishGitHubConnection } from "@/lib/server/github-callback";

// These tests replace only `fetch` and the browser's windows.
type Reply = { status: number; body?: unknown; reason?: string };
type Handler = (body: Record<string, unknown> | undefined) => Reply | Promise<Reply>;

const API = "/api/v1";
const AUTHORIZE = "https://github.com/login/oauth/authorize?state=s";
let routes: Record<string, Handler>;
let sent: { call: string; body: unknown }[];
let status: GitHubStatus;

class Channel {
  static open: Channel[] = [];
  onmessage: ((event: { data: unknown }) => void) | null = null;
  constructor() { Channel.open.push(this); }
  postMessage(data: unknown) {
    for (const other of Channel.open) if (other !== this) other.onmessage?.({ data });
  }
  close() { Channel.open = Channel.open.filter((item) => item !== this); }
}

const connected: GitHubStatus = {
  state: "connected", login: "octo", message: "Connected as octo.",
  install_url: "https://github.com/apps/forg/installations/new",
};
const disconnected: GitHubStatus = {
  state: "disconnected", login: null, install_url: null, message: "Connect GitHub to choose a repository.",
};

const remote = (id: number, name: string, changes: Partial<GitHubRepository> = {}): GitHubRepository => ({
  installation_id: 1, github_repository_id: id, owner: "acme", name, visibility: "private",
  default_branch: "main", updated_at: "2026-01-01T00:00:00Z", archived: false, ...changes,
});
const snapshot = (id: string, changes: Partial<Repository> = {}): Repository => ({
  id, display_name: "shop", source_type: "github", owner: "acme", name: "shop",
  selected_branch: "main", commit_sha: "abcdef1234567890", github_installation_id: 1,
  github_repository_id: 10, visibility: "private", ...changes,
});
const task = (repository_id: string | null = null) => ({
  id: "t1", description: "Add a cart", status: "queued", created_at: "2026-05-01T12:00:00Z",
  updated_at: "2026-05-01T12:00:00Z", error: null, repository_id,
});
const plan = {
  task_id: "t1", status: "planning",
  plan: {
    summary: "Build the cart", requirements: [], repository_facts: [], assumptions: [],
    files_likely_affected: [], implementation_steps: [{ order: 1, action: "Do it" }],
    potential_risks: [], verification_strategy: ["Check it"], clarifying_questions: [],
  },
};

const requests = (call: string) => sent.filter((item) => item.call === call).map((item) => item.body);
const mutations = () => sent.filter((item) => !item.call.startsWith("GET")).map((item) => item.call);
const composer = () => within(screen.getByRole("region", { name: "Task composer" }));
const trigger = () => composer().getAllByRole("button")[0];
const picker = () => within(screen.getByRole("dialog", { name: "Choose a repository" }));
const description = () => screen.getByLabelText("New task");

beforeEach(() => {
  sent = [];
  status = connected;
  Channel.open = [];
  sessionStorage.clear();
  routes = {
    [`GET ${API}/github/status`]: () => ({ status: 200, body: status }),
    [`GET ${API}/github/repositories`]: () => ({
      status: 200,
      body: {
        items: [remote(10, "shop"), remote(11, "docs", { visibility: "public", default_branch: "trunk" })],
        installations: 1, suspended_installations: 0, truncated: false,
      },
    }),
    [`GET ${API}/github/installations/1/repositories/10/branches`]: () => ({
      status: 200, body: { items: ["main", "dev"], default_branch: "main", truncated: false },
    }),
    [`GET ${API}/repositories`]: () => ({ status: 200, body: { items: [] } }),
    [`POST ${API}/github/repositories/select`]: (body) => ({
      status: 200,
      body: body?.github_repository_id === 11
        ? snapshot("r-docs", { name: "docs", github_repository_id: 11, visibility: "public", selected_branch: "trunk" })
        : snapshot(`r-${body?.branch ?? "main"}`, { selected_branch: String(body?.branch ?? "main") }),
    }),
    [`GET ${API}/tasks`]: () => ({ status: 200, body: { items: [], total: 0 } }),
    [`POST ${API}/tasks`]: (body) => ({ status: 201, body: task((body?.repository_id as string) ?? null) }),
    [`GET ${API}/tasks/t1`]: () => ({ status: 200, body: task() }),
    [`POST ${API}/tasks/t1/repository/inspect`]: () => ({ status: 200, body: {} }),
    [`POST ${API}/tasks/t1/plan`]: () => ({ status: 200, body: plan }),
  };
  vi.stubGlobal("BroadcastChannel", Channel);
  vi.stubGlobal("fetch", async (input: string, init?: RequestInit) => {
    const call = `${init?.method ?? "GET"} ${new URL(input, "http://forg.test").pathname}`;
    const body = typeof init?.body === "string" ? JSON.parse(init.body) : init?.body;
    sent.push({ call, body });
    const reply = (await routes[call]?.(body)) ?? { status: 404, body: { detail: "Not found." } };
    return {
      ok: reply.status < 400, status: reply.status, json: async () => reply.body,
      headers: new Headers(reply.reason ? { "x-forg-reason": reply.reason } : {}),
    };
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

async function start() {
  const user = userEvent.setup();
  render(<TaskWorkspace />);
  await composer().findByText(/^GitHub: (?!unknown)/);
  return user;
}

async function choose(user: ReturnType<typeof userEvent.setup>, name: RegExp) {
  await user.click(trigger());
  await user.click(await picker().findByRole("option", { name }));
  await waitFor(() => expect(composer().queryByText("Saving a snapshot…")).toBeNull());
}

describe("choosing a repository", () => {
  it("lists GitHub repositories with their details, and searches them", async () => {
    const user = await start();
    expect(trigger()).toHaveTextContent("Select a repository");
    await user.click(trigger());
    const shop = await picker().findByRole("option", { name: /acme\/shop/ });
    expect(shop).toHaveTextContent("private");
    expect(shop).toHaveTextContent("main");
    expect(shop).toHaveTextContent(/updated/);
    expect(picker().getByText("Connected as octo")).toBeInTheDocument();
    await user.type(picker().getByRole("combobox"), "ACME doc");
    expect(picker().getAllByRole("option")).toHaveLength(1);
    await user.type(picker().getByRole("combobox"), "x");
    expect(picker().getByText("No repository matches.")).toBeInTheDocument();
    await user.click(picker().getByRole("button", { name: "Refresh" }));
    expect(requests(`GET ${API}/github/repositories`)).toHaveLength(2);
  });

  it("works with the keyboard alone and keeps the draft", async () => {
    const user = await start();
    await user.type(description(), "Add a cart");
    trigger().focus();
    await user.keyboard("{Enter}");
    await picker().findAllByRole("option");
    expect(picker().getByRole("combobox")).toHaveFocus();
    await user.keyboard("{ArrowDown}{Enter}");
    expect(await composer().findByText("trunk")).toBeInTheDocument();
    expect(requests(`POST ${API}/github/repositories/select`)).toEqual([
      { installation_id: 1, github_repository_id: 11 },
    ]);
    expect(description()).toHaveValue("Add a cart");
    // Enter chose a repository; it must not submit the task as well.
    expect(requests(`POST ${API}/tasks`)).toEqual([]);
    await user.click(trigger());
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(trigger()).toHaveFocus();
  });

  it("switches branch and repository before submitting", async () => {
    const user = await start();
    await choose(user, /acme\/shop/);
    const branch = composer().getByLabelText("branch");
    await waitFor(() => expect(within(branch).getAllByRole("option")).toHaveLength(2));
    expect(within(branch).getByRole("option", { name: "main (default)" })).toBeInTheDocument();
    await user.selectOptions(branch, "dev");
    await waitFor(() => expect(composer().getByLabelText("branch")).toHaveValue("dev"));
    await choose(user, /acme\/docs/);
    await user.type(description(), "Fix typos");
    await user.click(composer().getByRole("button", { name: "Queue only" }));
    await waitFor(() => expect(description()).toHaveValue(""));
    expect(requests(`POST ${API}/tasks`)).toEqual([{ description: "Fix typos", repository_id: "r-docs" }]);
  });

  it("keeps the earlier selection if a new one fails", async () => {
    const user = await start();
    await choose(user, /acme\/shop/);
    routes[`POST ${API}/github/repositories/select`] = () => ({
      status: 409, reason: "github_access_lost", body: { detail: "FORG cannot access this repository on GitHub." },
    });
    await choose(user, /acme\/docs/);
    expect(screen.getByRole("alert")).toHaveTextContent("cannot access this repository");
    expect(trigger()).toHaveTextContent("acme/shop");
  });

  it("still offers public URLs, ZIP files and repositories added before", async () => {
    const zip = snapshot("zip-1", {
      display_name: "legacy", source_type: "zip", owner: null, name: null, selected_branch: null,
      commit_sha: null, github_installation_id: null, github_repository_id: null, visibility: null,
    });
    status = { ...disconnected, state: "not_configured", message: "GitHub is not configured. Set X on the backend." };
    routes[`GET ${API}/repositories`] = () => ({ status: 200, body: { items: [zip, snapshot("from-app")] } });
    routes[`POST ${API}/repositories/github`] = () => ({
      status: 201, body: snapshot("public-1", { name: "site", github_installation_id: null, github_repository_id: null, visibility: null }),
    });
    routes[`POST ${API}/repositories/zip`] = () => ({ status: 201, body: zip });
    const user = await start();
    await user.click(trigger());
    expect(picker().getByText(/not configured/)).toBeInTheDocument();
    expect(picker().queryByRole("button", { name: /Connect/ })).toBeNull();
    await user.click(await picker().findByRole("option", { name: /legacy/ }));
    expect(trigger()).toHaveTextContent("legacy");
    expect(picker).toThrow();

    await user.click(trigger());
    await user.type(picker().getByLabelText("Public GitHub URL"), "acme/site{Enter}");
    await waitFor(() => expect(trigger()).toHaveTextContent("acme/site"));
    expect(requests(`POST ${API}/repositories/github`)).toEqual([{ repository: "acme/site" }]);

    await user.click(trigger());
    const upload = picker().getByLabelText("Upload ZIP");
    const large = new File(["x"], "large.zip");
    Object.defineProperty(large, "size", { value: 10 * 1024 * 1024 + 1 });
    await user.upload(upload, large);
    expect(picker().getByRole("alert")).toHaveTextContent("at most 10 MB");
    const file = new File(["x"], "code.zip", { type: "application/zip" });
    await user.upload(upload, file);
    await waitFor(() => expect(trigger()).toHaveTextContent("legacy"));
    expect(requests(`POST ${API}/repositories/zip`)).toEqual([file]);
  });
});

describe("the GitHub connection", () => {
  const openWindow = (popup: object | null) => vi.spyOn(window, "open").mockReturnValue(popup as Window | null);

  it("connects in a separate window and then lists the repositories", async () => {
    status = disconnected;
    routes[`POST ${API}/github/connect`] = () => ({ status: 200, body: { authorize_url: AUTHORIZE } });
    const popup = { location: { href: "" }, close: vi.fn() };
    openWindow(popup);
    const user = await start();
    expect(trigger()).toHaveTextContent("Connect GitHub or select a repository");
    await user.type(description(), "Add a cart");
    await user.click(trigger());
    await user.click(picker().getByRole("button", { name: "Connect GitHub" }));
    await waitFor(() => expect(popup.location.href).toBe(AUTHORIZE));
    expect(requests(`GET ${API}/github/repositories`)).toEqual([]);

    status = connected;
    act(() => new Channel().postMessage("connected"));
    expect(await picker().findByRole("option", { name: /acme\/shop/ })).toBeInTheDocument();
    expect(description()).toHaveValue("Add a cart");
  });

  it.each([
    ["an address outside GitHub", { status: 200, body: { authorize_url: "https://evil.test/" } }, /unexpected GitHub address/],
    ["a refusal", { status: 429, body: { detail: "You have reached a FORG usage limit." } }, /usage limit/],
  ])("closes the window after %s", async (_, reply, message) => {
    status = disconnected;
    routes[`POST ${API}/github/connect`] = () => reply;
    const popup = { location: { href: "" }, close: vi.fn() };
    openWindow(popup);
    const user = await start();
    await user.click(trigger());
    await user.click(picker().getByRole("button", { name: "Connect GitHub" }));
    expect(await picker().findByRole("alert")).toHaveTextContent(message);
    expect(popup.close).toHaveBeenCalledOnce();
    expect(popup.location.href).toBe("");
  });

  it("restores the draft after a visit in the same tab", async () => {
    sessionStorage.setItem("forg:composer-draft", JSON.stringify({
      description: "Kept text", repository: null, result: "cancelled",
    }));
    status = disconnected;
    await start();
    expect(description()).toHaveValue("Kept text");
    expect(await picker().findByRole("alert")).toHaveTextContent("GitHub was not connected.");
    expect(sessionStorage).toHaveLength(0);
  });

  it("asks before disconnecting, and then drops the repository from GitHub", async () => {
    routes[`DELETE ${API}/github/connection`] = () => {
      status = disconnected;
      return { status: 204 };
    };
    const user = await start();
    await choose(user, /acme\/shop/);
    await user.click(trigger());
    await user.click(picker().getByRole("button", { name: "Disconnect" }));
    expect(mutations()).not.toContain(`DELETE ${API}/github/connection`);
    await user.click(picker().getByRole("button", { name: "Disconnect GitHub" }));
    expect(await picker().findByRole("button", { name: "Connect GitHub" })).toBeInTheDocument();
    await waitFor(() => expect(trigger()).toHaveTextContent("Connect GitHub or select a repository"));
    expect(picker().queryByRole("option")).toBeNull();
  });

  it("reports the end of a visit and closes the window", async () => {
    const received: unknown[] = [];
    new Channel().onmessage = (event) => received.push(event.data);
    const close = vi.spyOn(window, "close").mockImplementation(() => {});
    window.history.replaceState(null, "", "/github/done?installation_id=5&setup_action=install");
    render(<GitHubDone />);
    expect(await screen.findByText(/You can close this window/)).toBeInTheDocument();
    expect(received).toEqual(["installed"]);
    expect(close).toHaveBeenCalledOnce();
  });
});

describe("submitting", () => {
  it("inspects the snapshot before planning, and does not claim an execution", async () => {
    const user = await start();
    await choose(user, /acme\/shop/);
    await user.type(description(), "Add a cart");
    sent = [];
    fireEvent.keyDown(description(), { key: "Enter", ctrlKey: true });
    fireEvent.keyDown(description(), { key: "Enter", ctrlKey: true });
    expect(await screen.findByText("Planned, not executed. FORG changed no files and ran no code.")).toBeInTheDocument();
    expect(mutations()).toEqual([
      `POST ${API}/tasks`, `POST ${API}/tasks/t1/repository/inspect`, `POST ${API}/tasks/t1/plan`,
    ]);
    expect(requests(`POST ${API}/tasks`)).toEqual([{ description: "Add a cart", repository_id: "r-main" }]);
    // The next task usually belongs to the same repository.
    expect(trigger()).toHaveTextContent("acme/shop");
  });

  it("works without a repository", async () => {
    const user = await start();
    expect(composer().getByText(/the plan cannot use your code/)).toBeInTheDocument();
    await user.type(description(), "Plan a blog");
    await user.click(composer().getByRole("button", { name: "Plan task" }));
    await screen.findByText(/^Planned, not executed/);
    expect(mutations()).toEqual([`POST ${API}/tasks`, `POST ${API}/tasks/t1/plan`]);
  });

  it("only saves the task with Queue only", async () => {
    const user = await start();
    await user.type(description(), "Later");
    await user.click(composer().getByRole("button", { name: "Queue only" }));
    expect(await screen.findByText(/^Task saved in the queue/)).toBeInTheDocument();
    expect(mutations()).toEqual([`POST ${API}/tasks`]);
  });

  it("keeps the draft and asks to reconnect when GitHub access has ended", async () => {
    const user = await start();
    await choose(user, /acme\/shop/);
    await user.type(description(), "Add a cart");
    routes[`POST ${API}/tasks`] = () => {
      status = { ...disconnected, state: "revoked", login: "octo" };
      return { status: 409, reason: "github_reconnect", body: { detail: "Your GitHub connection has ended." } };
    };
    await user.click(composer().getByRole("button", { name: "Plan task" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("connection has ended");
    expect(await composer().findByText("GitHub: reconnect")).toBeInTheDocument();
    expect(description()).toHaveValue("Add a cart");
    await user.click(trigger());
    expect(picker().getByRole("button", { name: "Reconnect GitHub" })).toBeInTheDocument();
  });

  it("leaves the task queued if its repository cannot be inspected", async () => {
    routes[`POST ${API}/tasks/t1/repository/inspect`] = () => ({ status: 409, body: { detail: "The snapshot is unavailable." } });
    const user = await start();
    await choose(user, /acme\/shop/);
    await user.type(description(), "Add a cart");
    await user.click(composer().getByRole("button", { name: "Plan task" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("The snapshot is unavailable.");
    expect(mutations()).not.toContain(`POST ${API}/tasks/t1/plan`);
    expect(screen.queryByText(/^Planned/)).toBeNull();
  });
});

describe("indexing the selected repository", () => {
  const INDEX = `${API}/tasks/t1/repository/index`;
  let saved: ForgTask[];
  let stored: RepositoryIndex | null;

  const report = (state: RepositoryIndex["status"], deferred = 0, changes = {}): RepositoryIndex => ({
    task_id: "t1", status: state, eligible_files: 60, deferred_files: deferred, failed_files: 0,
    chunk_counts: { "project-code": 70, "project-docs": 5 }, error: null,
    updated_at: `${state}-${deferred}`, ...changes,
  });
  const strip = () => within(screen.getByRole("region", { name: "Repository index" }));
  const action = (name = "Index repository") => strip().getByRole("button", { name });
  const state = (text: string) =>
    waitFor(() => expect(strip().getByRole("status")).toHaveTextContent(text), { timeout: 3_000 });

  beforeEach(() => {
    saved = [];
    stored = null;
    routes[`POST ${API}/tasks/t1/repository/inspect`] = () => ({
      status: 200,
      body: {
        workspace_name: "shop", detected_languages: [], frameworks: [], dependency_manifests: [],
        structure: [], important_files: [], inspected_source_files: [], test_files: [],
        test_commands: [], file_count: 60,
      },
    });
    routes[`GET ${API}/tasks`] = () => ({ status: 200, body: { items: saved, total: saved.length } });
    routes[`GET ${API}/tasks/t1`] = () => ({ status: 200, body: saved[0] });
    routes[`POST ${API}/tasks`] = (body) => {
      saved = [{ ...task(body?.repository_id as string), description: String(body?.description) } as ForgTask];
      return { status: 201, body: saved[0] };
    };
    routes[`GET ${INDEX}`] = () => (stored ? { status: 200, body: stored } : { status: 404, body: { detail: "None." } });
    routes[`POST ${INDEX}`] = () => ({ status: 202, body: (stored = report("running", 60)) });
  });

  it("explains that a task is needed, then saves it once and indexes under it", async () => {
    const user = await start();
    expect(screen.queryByRole("region", { name: "Repository index" })).toBeNull();
    await choose(user, /acme\/shop/);
    await state("Not indexed");
    expect(action()).toBeDisabled();
    expect(strip().getByText(/Describe one below first/)).toBeInTheDocument();

    await user.type(description(), "Add a cart");
    expect(strip().getByText(/saves your description to the queue first/)).toBeInTheDocument();
    sent = [];
    const button = action();
    act(() => { button.click(); button.click(); });
    await state("Indexing");
    expect(await strip().findByText("Indexing 60 files…")).toBeInTheDocument();
    expect(action("Indexing…")).toBeDisabled();
    expect(description()).toHaveValue("");
    // The task details show the same operation and did not start another.
    const details = within(await screen.findByRole("region", { name: "Task repository" }));
    expect(details.getByRole("status")).toHaveTextContent("Indexing");
    expect(details.getByRole("button", { name: "Indexing…" })).toBeDisabled();

    stored = report("complete");
    await state("Indexed");
    expect(details.getByRole("status")).toHaveTextContent("Indexed");
    expect(strip().getByText("60 of 60 files processed · 75 chunks in Pinecone")).toBeInTheDocument();
    expect(strip().queryByRole("button", { name: /repository|indexing/i })).toBeNull();
    // Nothing was planned or executed.
    expect(mutations()).toEqual([`POST ${API}/tasks`, `POST ${API}/tasks/t1/repository/inspect`, `POST ${INDEX}`]);
    expect(requests(`POST ${API}/tasks`)).toEqual([{ description: "Add a cart", repository_id: "r-main" }]);
  });

  it("uses an existing task for the same snapshot, even a planned one", async () => {
    saved = [{ ...task("r-main"), status: "planning" } as ForgTask];
    const user = await start();
    await choose(user, /acme\/shop/);
    expect(await strip().findByText(/Runs under your task “Add a cart”/)).toBeInTheDocument();
    await user.type(description(), "Another");
    await user.click(action());
    await state("Indexing");
    expect(requests(`POST ${API}/tasks`)).toEqual([]);
    expect(description()).toHaveValue("Another");
  });

  it("finds the index of an older task", async () => {
    saved = [
      { ...task("r-main"), id: "t2", created_at: "2026-05-02T12:00:00Z" } as ForgTask,
      task("r-main") as ForgTask,
      { ...task("other"), id: "t3" } as ForgTask,
    ];
    stored = report("complete");
    const user = await start();
    await choose(user, /acme\/shop/);
    await state("Indexed");
    expect(requests(`GET ${API}/tasks/t3/repository/index`)).toEqual([]);
    // Another branch is another snapshot.
    await waitFor(() => expect(within(composer().getByLabelText("branch")).getAllByRole("option")).toHaveLength(2));
    await user.selectOptions(composer().getByLabelText("branch"), "dev");
    await state("Not indexed");
  });

  it("shows a failure, and retries it", async () => {
    saved = [task("r-main") as ForgTask];
    stored = report("failed", 0, { failed_files: 2, error: "Some files failed." });
    const user = await start();
    await choose(user, /acme\/shop/);
    await state("Failed");
    expect(strip().getByRole("alert")).toHaveTextContent("Some files failed.");
    expect(strip().getByText("58 of 60 files processed · 2 failed")).toBeInTheDocument();
    routes[`POST ${INDEX}`] = () => ({ status: 202, body: (stored = report("complete")) });
    await user.click(action("Retry indexing"));
    await state("Indexed");
    expect(strip().queryByRole("alert")).toBeNull();
    expect(requests(`POST ${INDEX}`)).toHaveLength(1);
  });

  it("refreshes on request, and keeps a confirmed state if that fails", async () => {
    saved = [task("r-main") as ForgTask];
    const user = await start();
    await choose(user, /acme\/shop/);
    await state("Not indexed");
    stored = report("complete");
    await user.click(action("Refresh index status"));
    await state("Indexed");
    routes[`GET ${INDEX}`] = () => ({ status: 500, body: { detail: "Try later." } });
    await user.click(action("Refresh index status"));
    expect(await strip().findByRole("alert")).toHaveTextContent("Try later.");
    await state("Indexed");
  });

  it("keeps the draft and indexes nothing if the task is refused", async () => {
    routes[`POST ${API}/tasks`] = () => ({ status: 429, body: { detail: "You have reached a FORG usage limit." } });
    const user = await start();
    await choose(user, /acme\/shop/);
    await user.type(description(), "Add a cart");
    await state("Not indexed");
    await user.click(action());
    expect(await screen.findByRole("alert")).toHaveTextContent("usage limit");
    expect(description()).toHaveValue("Add a cart");
    expect(requests(`POST ${INDEX}`)).toEqual([]);
    expect(action()).toBeEnabled();
  });
});

describe("GitHub's answer on the server", () => {
  const finish = (query: string, token: string | undefined = "token") =>
    finishGitHubConnection(new URLSearchParams(query), token, "http://api.test/");

  it("passes the code on as the signed-in user", async () => {
    const send = vi.fn(async (..._: unknown[]) => Response.json({ login: "octo", install_url: null }));
    vi.stubGlobal("fetch", send);
    expect(await finish("code=c&state=s&installation_id=5")).toBe("/github/done?result=connected");
    const [url, init] = send.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://api.test/api/v1/github/callback");
    expect(init.body).toBe(JSON.stringify({ code: "c", state: "s" }));
    expect(init.headers).toMatchObject({ Authorization: "Bearer token" });
  });

  it.each([
    ["https://github.com/apps/forg/installations/new", "https://github.com/apps/forg/installations/new"],
    ["https://evil.test/apps/", "/github/done?result=connected"],
  ])("continues only to GitHub: %s", async (next, expected) => {
    vi.stubGlobal("fetch", async () => Response.json({ install_url: next }));
    expect(await finish("code=c&state=s")).toBe(expected);
  });

  it("reports refusals and missing parts without contacting the API", async () => {
    const send = vi.fn(async () => new Response("{}", { status: 400 }));
    vi.stubGlobal("fetch", send);
    expect(await finish("error=access_denied")).toBe("/github/done?result=cancelled");
    expect(await finish("code=c")).toBe("/github/done?result=failed");
    expect(await finish("code=c&state=s", "")).toBe("/github/done?result=failed");
    expect(send).not.toHaveBeenCalled();
    expect(await finish("code=c&state=s")).toBe("/github/done?result=failed");
  });
});

it("describes when a repository last changed", () => {
  const now = Date.parse("2026-06-15T12:00:00Z");
  expect(updatedLabel("2026-06-15T11:50:00Z", now)).toBe("updated just now");
  expect(updatedLabel("2026-06-15T07:00:00Z", now)).toBe("updated 5h ago");
  expect(updatedLabel("2026-06-12T12:00:00Z", now)).toBe("updated 3d ago");
  expect(updatedLabel("2025-06-12T12:00:00Z", now)).toBe("updated 2025-06-12");
  expect(updatedLabel(null, now)).toBeNull();
});
