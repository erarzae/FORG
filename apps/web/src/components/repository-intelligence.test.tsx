import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TaskWorkspace } from "@/components/task-workspace";
import type {
  ForgTask,
  PlanningContext,
  Repository,
  RepositoryIndex,
  RepositoryInspection,
  RetrievalStatus,
} from "@/lib/api/client";

// The client reads its address when it is first imported.
// These tests replace only `fetch`, so the real client, hooks and components run.
type Reply = { status: number; body: unknown };
type Handler = (body: Record<string, unknown> | undefined) => Reply | Promise<Reply>;

const API = "/api/v1";
let tasks: ForgTask[];
let routes: Record<string, Handler>;
let calls: string[];

const ok = (body: unknown, status = 200): Reply => ({ status, body });
const failure = (status: number, detail: string): Reply => ({ status, body: { detail } });
const count = (call: string) => calls.filter((item) => item === call).length;

const repository: Repository = {
  id: "repo-1",
  display_name: "acme/shop",
  source_type: "github",
  owner: "acme",
  name: "shop",
  selected_branch: "main",
  commit_sha: "abcdef1234567890",
};

function task(id: string, changes: Partial<ForgTask> = {}): ForgTask {
  return {
    id,
    description: `Task ${id}`,
    status: "queued",
    created_at: "2026-05-01T12:00:00Z",
    updated_at: "2026-05-01T12:00:00Z",
    error: null,
    retrieval_status: null,
    repository_id: null,
    ...changes,
  };
}

function index(status: RepositoryIndex["status"], deferred = 0, changes = {}): RepositoryIndex {
  return {
    task_id: "one",
    status,
    eligible_files: 60,
    deferred_files: deferred,
    failed_files: 0,
    chunk_counts: { "project-code": 70, "project-docs": 5 },
    error: null,
    updated_at: `${status}-${deferred}`,
    ...changes,
  };
}

function planned(id: string, retrieval_status: RetrievalStatus | null, context: PlanningContext | null) {
  tasks.push(task(id, { status: "planning", repository_id: "repo-1", retrieval_status }));
  routes[`GET ${API}/tasks/${id}/plan`] = () =>
    ok({
      task_id: id,
      status: "planning",
      retrieval_status,
      context,
      plan: {
        summary: `Plan for ${id}`,
        requirements: [],
        repository_facts: [],
        assumptions: [],
        files_likely_affected: [],
        implementation_steps: [{ order: 1, action: "Do it" }],
        potential_risks: [],
        verification_strategy: ["Check it"],
        clarifying_questions: [],
      },
    });
}

/** Let pending requests finish, and optionally move the clock. */
async function settle(ms = 0) {
  await act(async () => { await vi.advanceTimersByTimeAsync(ms); });
  // Rendering can start further requests.
  for (let i = 0; i < 3; i += 1) await act(async () => { await vi.advanceTimersByTimeAsync(0); });
}

async function open(id: string) {
  render(<TaskWorkspace />);
  await settle();
  await select(id);
}

async function select(id: string) {
  const history = screen.getByRole("region", { name: "Task history" });
  fireEvent.click(within(history).getByRole("button", { name: new RegExp(`^Task ${id}`) }));
  await settle();
}

async function click(name: string) {
  fireEvent.click(screen.getByRole("button", { name }));
  await settle();
}

const panel = () => within(screen.getByRole("region", { name: "Task repository" }));
const evidence = () => within(screen.getByRole("region", { name: "Retrieval evidence" }));

beforeEach(() => {
  vi.useFakeTimers();
  tasks = [];
  calls = [];
  routes = {
    [`GET ${API}/repositories`]: () => ok({ items: [] }),
    [`GET ${API}/repositories/repo-1`]: () => ok(repository),
    [`POST ${API}/tasks/one/repository/inspect`]: () =>
      ok({
        workspace_name: "shop",
        detected_languages: ["Python"],
        frameworks: [],
        dependency_manifests: [],
        structure: [],
        important_files: [],
        inspected_source_files: [],
        test_files: [],
        test_commands: [],
        file_count: 60,
      } satisfies RepositoryInspection),
  };
  vi.stubGlobal("fetch", async (input: string, init?: RequestInit) => {
    const path = new URL(input, "http://forg.test").pathname;
    const call = `${init?.method ?? "GET"} ${path}`;
    calls.push(call);
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    const single = tasks.find((item) => path === `${API}/tasks/${item.id}`);
    const reply = routes[call]
      ? await routes[call](body)
      : call === `GET ${API}/tasks`
        ? ok({ items: tasks, total: tasks.length })
        : single
          ? ok(single)
          : failure(404, "Not found.");
    // A real Response reads its body outside the fake clock.
    return { ok: reply.status < 400, status: reply.status, headers: new Headers(), json: async () => reply.body };
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("attaching a repository", () => {
  beforeEach(() => {
    tasks = [task("one")];
    routes[`PUT ${API}/tasks/one/repository`] = (body) => {
      tasks = [{ ...tasks[0], repository_id: String(body?.repository_id), updated_at: "2026-05-01T12:01:00Z" }];
      return ok({});
    };
  });

  const enter = (value: string) =>
    fireEvent.change(screen.getByLabelText("GitHub repository URL"), { target: { value } });

  it("registers the URL through the intake API and attaches the result", async () => {
    const register = vi.fn((_: unknown) => ok(repository, 201));
    routes[`POST ${API}/repositories/github`] = register;
    await open("one");
    expect(screen.getByRole("button", { name: "Attach repository" })).toBeDisabled();
    enter("  https://github.com/acme/shop ");
    await click("Attach repository");

    expect(register).toHaveBeenCalledExactlyOnceWith({ repository: "https://github.com/acme/shop" });
    expect(tasks[0].repository_id).toBe("repo-1");
    expect(panel().getByText("acme/shop (main @ abcdef1)")).toBeInTheDocument();
    expect(panel().getByRole("status")).toHaveTextContent("Not indexed");
    expect(screen.queryByLabelText("GitHub repository URL")).not.toBeInTheDocument();
  });

  it("shows the API's error and does not register twice when attaching is retried", async () => {
    const attach = routes[`PUT ${API}/tasks/one/repository`];
    routes[`POST ${API}/repositories/github`] = () => failure(422, "Only public repositories are supported.");
    await open("one");
    enter("acme/private");
    await click("Attach repository");
    expect(panel().getByRole("alert")).toHaveTextContent("Only public repositories are supported.");

    routes[`POST ${API}/repositories/github`] = () => ok(repository, 201);
    routes[`PUT ${API}/tasks/one/repository`] = () => failure(503, "Try again shortly.");
    calls = [];
    enter("acme/shop");
    await click("Attach repository");
    expect(panel().getByRole("alert")).toHaveTextContent("Try again shortly.");
    routes[`PUT ${API}/tasks/one/repository`] = attach;
    await click("Attach repository");
    expect(tasks[0].repository_id).toBe("repo-1");
    expect(panel().queryByRole("alert")).not.toBeInTheDocument();
    expect(count(`POST ${API}/repositories/github`)).toBe(1);
  });

  it("can reuse a repository that was added before", async () => {
    routes[`GET ${API}/repositories`] = () => ok({ items: [repository] });
    await open("one");
    fireEvent.change(screen.getByLabelText("Or use one added before"), { target: { value: "repo-1" } });
    await click("Attach repository");
    expect(tasks[0].repository_id).toBe("repo-1");
    expect(count(`POST ${API}/repositories/github`)).toBe(0);
  });
});

describe("indexing", () => {
  const url = `${API}/tasks/one/repository/index`;
  let stored: RepositoryIndex | null;

  beforeEach(() => {
    tasks = [task("one", { repository_id: "repo-1" }), task("two")];
    stored = null;
    routes[`GET ${url}`] = () => (stored ? ok(stored) : failure(404, "Not indexed."));
  });

  it("repeats bounded batches until complete", async () => {
    const batches = [index("partial", 36), index("partial", 12), index("complete")];
    routes[`POST ${url}`] = () => {
      stored = index("running", 60, { updated_at: `start-${batches.length}` });
      return ok(stored, 202);
    };
    await open("one");
    expect(panel().getByRole("status")).toHaveTextContent("Not indexed");

    await click("Index repository");
    expect(panel().getByRole("status")).toHaveTextContent("Indexing");
    const shown = ["Indexing 60 files…", "24 of 60 files", "48 of 60 files"];
    for (const remaining of [2, 1, 0]) {
      // While a batch runs, it is only watched.
      const started = count(`POST ${url}`);
      await settle(3_000);
      expect(count(`POST ${url}`)).toBe(started);
      expect(panel().getByText(new RegExp(`^${shown[2 - remaining]}`))).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Generate plan" })).toBeDisabled();
      stored = batches.shift() ?? null;
      await settle(1_000);
      expect(batches).toHaveLength(remaining);
    }
    expect(count(`POST ${url}`)).toBe(3);
    expect(panel().getByRole("status")).toHaveTextContent("Indexed");
    expect(panel().getByText("60 of 60 files processed · 75 chunks in Pinecone")).toBeInTheDocument();
    expect(panel().queryByRole("button", { name: /index/i })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Generate plan" })).toBeEnabled();
  });

  it("can index the repository of a planned task", async () => {
    tasks = [];
    planned("one", "no_results", null);
    routes[`POST ${url}`] = () => ok((stored = index("complete")), 202);
    await open("one");
    expect(panel().queryByRole("button", { name: "Change" })).not.toBeInTheDocument();
    await click("Index repository");
    expect(panel().getByRole("status")).toHaveTextContent("Indexed");
  });

  it("starts one operation however often the button is clicked", async () => {
    routes[`POST ${url}`] = () => ok((stored = index("running", 60)), 202);
    await open("one");
    const button = screen.getByRole("button", { name: "Index repository" });
    act(() => { button.click(); button.click(); });
    await settle();
    expect(count(`POST ${API}/tasks/one/repository/inspect`)).toBe(1);
    expect(count(`POST ${url}`)).toBe(1);
    expect(screen.getByRole("button", { name: "Indexing…" })).toBeDisabled();
    expect(screen.getByRole("button", { name: /inspect/i })).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Change" })).not.toBeInTheDocument();
  });

  it("shows a failed batch and can retry it", async () => {
    routes[`POST ${url}`] = () =>
      ok((stored = index("failed", 0, { failed_files: 2, error: "2 files could not be indexed." })), 202);
    await open("one");
    await click("Index repository");
    expect(panel().getByRole("status")).toHaveTextContent("Failed");
    expect(panel().getByRole("alert")).toHaveTextContent("2 files could not be indexed.");
    expect(panel().getByText("58 of 60 files processed · 2 failed")).toBeInTheDocument();

    routes[`POST ${url}`] = () => ok((stored = index("complete")), 202);
    await click("Retry indexing");
    expect(panel().getByRole("status")).toHaveTextContent("Indexed");
    expect(panel().queryByRole("alert")).not.toBeInTheDocument();
  });

  it("shows a refused request as failed", async () => {
    routes[`POST ${url}`] = () => failure(503, "Pinecone indexing is not configured.");
    await open("one");
    await click("Index repository");
    expect(panel().getByRole("status")).toHaveTextContent("Failed");
    expect(panel().getByRole("alert")).toHaveTextContent("Pinecone indexing is not configured.");
  });

  it("follows a batch that is already running instead of starting another", async () => {
    stored = index("running", 60);
    await open("one");
    expect(panel().getByRole("status")).toHaveTextContent("Indexing");
    stored = index("partial", 36);
    await settle(1_000);
    expect(panel().getByRole("status")).toHaveTextContent("Incomplete");
    expect(screen.getByRole("button", { name: "Continue indexing" })).toBeEnabled();
    expect(count(`POST ${url}`)).toBe(0);

    // Another tab starts it first.
    routes[`POST ${url}`] = () => {
      stored = index("running", 36);
      return failure(409, "Repository indexing is already running.");
    };
    await click("Continue indexing");
    expect(panel().getByRole("status")).toHaveTextContent("Indexing");
    stored = index("complete");
    await settle(1_000);
    expect(panel().getByRole("status")).toHaveTextContent("Indexed");
    expect(panel().queryByRole("alert")).not.toBeInTheDocument();
  });

  it("shows a conflict that is not about this task's index", async () => {
    routes[`POST ${url}`] = () => failure(409, "The repository attached to this task has changed.");
    await open("one");
    await click("Index repository");
    expect(panel().getByRole("alert")).toHaveTextContent("has changed");
  });

  it("stops if batches make no progress", async () => {
    routes[`POST ${url}`] = () => ok((stored = index("partial", 36)), 202);
    await open("one");
    await click("Index repository");
    expect(panel().getByRole("alert")).toHaveTextContent("stopped making progress");
    expect(count(`POST ${url}`)).toBe(2);
  });

  it("stops watching a batch that no longer changes", async () => {
    stored = index("running", 60);
    await open("one");
    await settle(125_000);
    expect(panel().getByRole("alert")).toHaveTextContent("stopped responding");
    expect(screen.getByRole("button", { name: "Retry indexing" })).toBeEnabled();
  });

  it("starts no more batches after another task is selected", async () => {
    routes[`POST ${url}`] = () => ok((stored = index("running", 60)), 202);
    await open("one");
    await click("Index repository");
    await select("two");
    stored = index("partial", 36);
    await settle(5_000);
    expect(count(`POST ${url}`)).toBe(1);
    expect(panel().getByText(/No repository attached/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Generate plan" })).toBeEnabled();
  });
});

describe("retrieval evidence", () => {
  const none = { sources: [], inspection_supplied: false, caller_context_supplied: false };
  const source = (path: string) => ({
    namespace: "project-code" as const,
    source_path: path,
    start_line: 10,
    end_line: 24,
    score: 0.8764,
  });

  it("shows each retrieved excerpt and what the planner received", async () => {
    planned("one", "successful", {
      sources: [source("src/cart.py"), { ...source("README.md"), namespace: "project-docs", score: null }],
      inspection_supplied: true,
      caller_context_supplied: false,
    });
    await open("one");
    expect(evidence().getByText("Evidence found")).toBeInTheDocument();
    const [first, second, ...rest] = evidence().getAllByRole("listitem");
    expect(rest).toEqual([]);
    expect(first).toHaveTextContent("src/cart.pyLines 10–24 · project-code · score 0.876");
    expect(second).toHaveTextContent("README.mdLines 10–24 · project-docs");
    expect(second).not.toHaveTextContent("score");
    expect(evidence().getByText(/Pinecone excerpts \+ repository inspection/)).toBeInTheDocument();
  });

  it.each([
    ["no_results", "No matching evidence", "found nothing usable"],
    ["unavailable", "Retrieval failed", "could not be searched"],
    ["disabled", "Retrieval off", "turned off"],
  ] as const)("does not credit Pinecone when retrieval is %s", async (status, label, text) => {
    planned("one", status, none);
    await open("one");
    expect(evidence().getByText(label)).toBeInTheDocument();
    expect(evidence().getByText(new RegExp(`${text}.*did not contribute`))).toBeInTheDocument();
    expect(evidence().getByText(/based only on the task description/)).toBeInTheDocument();
    expect(evidence().queryByRole("listitem")).not.toBeInTheDocument();
    expect(evidence().queryByText(/Evidence found|Pinecone excerpts/)).not.toBeInTheDocument();
    // The task list says the same.
    expect(screen.getByRole("button", { name: /^Task one/ })).toHaveTextContent(label);
  });

  it("shows why retrieval failed", async () => {
    planned("one", "unavailable", { ...none, retrieval_message: "Pinecone rejected the API key." });
    await open("one");
    expect(evidence().getByText("Pinecone rejected the API key.")).toBeInTheDocument();
  });

  it("clears the details and the row when the open task is deleted", async () => {
    planned("one", "no_results", none);
    planned("two", "no_results", none);
    routes[`DELETE ${API}/tasks/one`] = () => {
      tasks = tasks.filter((item) => item.id !== "one");
      return ok({ deleted: true });
    };
    await open("one");
    await click("Delete task: Task one");
    await click("Delete task");
    expect(screen.queryByRole("button", { name: /^Task one/ })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^Task two/ })).toBeInTheDocument();
    expect(screen.getByText("Select a task to review its request and current state.")).toBeInTheDocument();
    expect(screen.queryByText("Plan for one")).not.toBeInTheDocument();
  });

  it("does not guess for plans made before it was recorded", async () => {
    planned("one", null, null);
    await open("one");
    expect(evidence().getByText("Not recorded")).toBeInTheDocument();
    expect(evidence().queryByText(/given to the planner/)).not.toBeInTheDocument();
  });

  it("shows each task its own evidence, even if an answer arrives late", async () => {
    for (const id of ["one", "two"]) {
      planned(id, "successful", { ...none, sources: [source(`${id}.py`)] });
    }
    let answer = () => {};
    const path = `GET ${API}/tasks/one/plan`;
    const reply = routes[path];
    routes[path] = async (body) => {
      await new Promise<void>((resolve) => { answer = resolve; });
      return reply(body);
    };
    await open("one");
    await select("two");
    answer();
    await settle();
    expect(evidence().getByText("two.py")).toBeInTheDocument();
    expect(screen.queryByText("one.py")).not.toBeInTheDocument();
  });

  it("never shows a new plan's evidence under another task", async () => {
    planned("two", "no_results", none);
    planned("one", "successful", { ...none, sources: [source("one.py")] });
    const reply = routes[`GET ${API}/tasks/one/plan`];
    tasks = tasks.map((item) => (item.id === "one" ? { ...item, status: "queued" } : item));
    let answer = () => {};
    routes[`POST ${API}/tasks/one/plan`] = async (body) => {
      await new Promise<void>((resolve) => { answer = resolve; });
      return reply(body);
    };
    await open("one");
    await click("Generate plan");
    await select("two");
    answer();
    await settle();
    expect(screen.queryByText("one.py")).not.toBeInTheDocument();
  });
});
