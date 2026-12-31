import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Dashboard } from "@/components/dashboard";
import type { ExecutionStatus, ForgTask, PineconeStatus, TaskExecution, TaskStatus } from "@/lib/api/client";

const API = "/api/v1";
let tasks: ForgTask[];
let calls: string[];
let requested: string[];
let keys: (string | null)[];
let healthy: boolean;
let configured: { agent_runtime: string; planner: string };
let execution: ExecutionStatus | null;
let runs: TaskExecution[];
let refusal: string | null;
let slowRead: Promise<void> | null;
let pinecone: PineconeStatus | null;

function task(id: string, status: TaskStatus, minute = 0): ForgTask {
  const time = `2026-05-01T12:0${minute}:00Z`;
  return { id, description: `Task ${id}`, status, created_at: time, updated_at: time, error: null };
}

const row = (name: string) =>
  screen.getByText(name, { selector: "dt" }).nextElementSibling as HTMLElement;
const pineconeCalls = () => calls.filter((call) => call.includes("/knowledge/"));

async function settle(ms = 0) {
  await act(async () => { await vi.advanceTimersByTimeAsync(ms); });
  for (let i = 0; i < 3; i += 1) await act(async () => { await vi.advanceTimersByTimeAsync(0); });
}

async function open() {
  render(<Dashboard email="dev@example.com" signOut={async () => {}} />);
  await settle();
}

beforeEach(() => {
  vi.useFakeTimers();
  tasks = [];
  calls = [];
  requested = [];
  keys = [];
  healthy = true;
  configured = { agent_runtime: "not_configured", planner: "not_configured" };
  execution = { state: "not_configured", provider: "sprites", message: "Set SPRITES_ENABLED=true on the backend.", allowed: true, may_check: true, connected_repositories: false };
  runs = [];
  refusal = null;
  slowRead = null;
  pinecone = null;
  vi.stubGlobal("fetch", async (input: string, init?: RequestInit) => {
    const path = new URL(input, "http://forg.test").pathname;
    const call = `${init?.method ?? "GET"} ${path}`;
    calls.push(call);
    const reply = (body: unknown, status = 200) => ({ ok: status < 400, status, headers: new Headers(), json: async () => body });
    if (!healthy) throw new TypeError("Failed to fetch");
    if (path === `${API}/health`) {
      return reply({ status: "ok", service: "forg-api", ...configured });
    }
    if (path === `${API}/execution/status` && execution) return reply(execution);
    if (path === `${API}/tasks/a/executions/latest` && slowRead) {
      await slowRead;
      return reply({ detail: "This task has no execution." }, 404);
    }
    if (path === `${API}/tasks/a/executions/latest` && runs.length > 0) {
      return reply(runs.length > 1 ? runs.shift() : runs[0]);
    }
    if (call === `POST ${API}/tasks/a/executions`) {
      keys.push(new Headers(init?.headers).get("Idempotency-Key"));
      if (refusal) return reply({ detail: refusal }, 503);
      requested.push(String(init?.body));
      return reply(runs.shift(), 202);
    }
    if (path === `${API}/repositories`) return reply({ items: [] });
    if (path === `${API}/knowledge/connection-status` && pinecone) return reply(pinecone);
    if (call === `POST ${API}/tasks`) {
      tasks = [{ ...task("new", "queued"), description: JSON.parse(String(init?.body)).description }];
      return reply(tasks[0], 201);
    }
    if (path === `${API}/tasks`) return reply({ items: tasks, total: tasks.length });
    const single = tasks.find((item) => path === `${API}/tasks/${item.id}`);
    return single ? reply(single) : reply({ detail: "Not found." }, 404);
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("system status", () => {
  it("shows what the API reports and never presents execution as available", async () => {
    await open();
    expect(row("API")).toHaveTextContent("Connected");
    expect(row("Agent runtime")).toHaveTextContent("Not configured");
    expect(row("Execution")).toHaveTextContent("Not configured");
    expect(row("Planner (Gemini)")).toHaveTextContent("Not configured");
  });

  it("shows the runtime and the planner that are configured", async () => {
    configured = { agent_runtime: "sprite", planner: "configured" };
    await open();
    expect(row("Agent runtime")).toHaveTextContent("In a Sprite");
    expect(row("Planner (Gemini)")).toHaveTextContent("Configured");
    healthy = false;
    await settle(15_000);
    expect(row("Planner (Gemini)")).toHaveTextContent("Unknown");
  });

  it("keeps the last result while checking again, then reports a lost connection", async () => {
    await open();
    healthy = false;
    const seen: (string | null)[] = [];
    const watcher = new MutationObserver(() => seen.push(row("API").textContent));
    watcher.observe(document.body, { subtree: true, characterData: true, childList: true });
    await settle(15_000);
    watcher.disconnect();
    expect(seen).not.toContain("Checking");
    expect(row("API")).toHaveTextContent("Disconnected");
    expect(row("Agent runtime")).toHaveTextContent("Unknown");
    healthy = true;
    await settle(15_000);
    expect(row("API")).toHaveTextContent("Connected");
  });

  const ready: PineconeStatus = {
    enabled: true, configured: true, connected: true, index_name: "forg",
    index_exists: true, compatible: true, message: "Pinecone is ready.",
  };

  it.each([
    [{}, "Ready"],
    [{ enabled: false, connected: false }, "Disabled"],
    [{ configured: false, connected: false }, "Not configured"],
    [{ connected: false }, "Unreachable"],
    [{ index_exists: false, compatible: false }, "No index"],
    [{ compatible: false }, "Incompatible index"],
  ])("contacts Pinecone only when asked: %o", async (changes, label) => {
    pinecone = { ...ready, ...changes };
    await open();
    await settle(60_000);
    expect(pineconeCalls()).toEqual([]);
    expect(row("Pinecone")).toHaveTextContent("Not checked");
    fireEvent.click(screen.getByRole("button", { name: "Check Pinecone" }));
    await settle();
    expect(pineconeCalls()).toHaveLength(1);
    expect(within(row("Pinecone")).getByText(label)).toBeInTheDocument();
  });

  it("reports a failed Pinecone check", async () => {
    await open();
    fireEvent.click(screen.getByRole("button", { name: "Check Pinecone" }));
    await settle();
    expect(row("Pinecone")).toHaveTextContent("Check failed");
    expect(screen.getByText("Not found.")).toBeInTheDocument();
  });
});

describe("tasks", () => {
  const input = () => screen.getByLabelText("New task");

  it("counts tasks and opens one from recent activity, newest first", async () => {
    tasks = [task("a", "queued", 1), task("b", "failed", 3), task("c", "planning", 2)];
    await open();
    expect(row("Active tasks")).toHaveTextContent("2");
    expect(row("Finished tasks")).toHaveTextContent("1");
    const activity = within(screen.getByRole("region", { name: "Recent activity" }));
    expect(activity.getAllByRole("button").map((item) => item.getAttribute("aria-label"))).toEqual([
      "Open Task b", "Open Task c", "Open Task a",
    ]);
    fireEvent.click(activity.getByRole("button", { name: "Open Task a" }));
    await settle();
    const details = within(screen.getByRole("region", { name: "Selected task details" }));
    expect(details.getByText("Execution").nextElementSibling).toHaveTextContent("Not configured");
    expect(details.getByText("Planning").nextElementSibling).toHaveTextContent("Not started");
  });

  it("submits with Ctrl+Enter, but not when empty or with Enter alone", async () => {
    await open();
    const posts = () => calls.filter((call) => call.startsWith("POST"));
    fireEvent.keyDown(input(), { key: "Enter", ctrlKey: true });
    fireEvent.change(input(), { target: { value: "Add a cart" } });
    fireEvent.keyDown(input(), { key: "Enter" });
    await settle();
    expect(posts()).toEqual([]);
    fireEvent.keyDown(input(), { key: "Enter", ctrlKey: true });
    await settle();
    expect(posts()[0]).toBe(`POST ${API}/tasks`);
    // Planning runs no code, so submitting may start it. Nothing may start an execution.
    expect(posts().slice(1).every((call) => call.endsWith("/plan"))).toBe(true);
    expect(input()).toHaveValue("");
  });
});

describe("remote execution", () => {
  const OUTPUT = "FORG_SPRITES_EXECUTION_OK\n";
  const ready: ExecutionStatus = { state: "ready", provider: "sprites", message: "Enabled.", allowed: true, may_check: true, connected_repositories: false };

  function run(changes: Partial<TaskExecution> = {}): TaskExecution {
    return {
      id: "run-1", task_id: "a", kind: "connectivity_check", state: "accepted",
      message: null, round: 0, max_rounds: 0,
      active: true, interrupted: false, command: "printf 'FORG_SPRITES_EXECUTION_OK\\n'",
      sandbox_provider: null, sandbox_state: null, sandbox_code: null,
      requested_at: "2026-05-01T12:00:00Z", started_at: null, completed_at: null,
      exit_code: null, stdout: null, stderr: null, output_truncated: null,
      timed_out: false, duration_ms: null, error_code: null, error_message: null,
      ...changes,
    };
  }
  const done = (changes: Partial<TaskExecution> = {}) => run({
    state: "succeeded", active: false, exit_code: 0, stdout: OUTPUT, stderr: "",
    output_truncated: false, duration_ms: 1234, sandbox_provider: "sprites",
    sandbox_state: "deleted", ...changes,
  });
  const panel = () => within(screen.getByRole("region", { name: "Remote execution" }));
  const status = () => panel().getByRole("status");
  const start = () => panel().queryByRole("button");

  async function openTask(state: TaskStatus = "queued") {
    tasks = [task("a", state)];
    await open();
    fireEvent.click(screen.getByRole("button", { name: "Open Task a" }));
    await settle();
  }

  it("says why execution is not configured, and offers no way to start it", async () => {
    await openTask();
    expect(status()).toHaveTextContent("Not configured");
    expect(panel().getByText(/SPRITES_ENABLED=true/)).toBeInTheDocument();
    expect(start()).toBeNull();
    expect(screen.getByText("execution: not configured")).toBeInTheDocument();
  });

  it("offers developers no connectivity check, which is for administrators", async () => {
    execution = { ...ready, may_check: false };
    await openTask("planning");
    expect(panel().queryByText(/connectivity check/i)).toBeNull();
    expect(panel().queryByText(/cannot run code/)).toBeNull();
    expect(start()).toBeNull();
  });

  it("says so if the account cannot run code at all", async () => {
    execution = { ...ready, allowed: false, may_check: false };
    await openTask("planning");
    expect(panel().getByText(/cannot run code/)).toBeInTheDocument();
    expect(start()).toBeNull();
  });

  it("shows an unknown configuration as unknown", async () => {
    execution = null;
    await openTask();
    expect(status()).toHaveTextContent("Unknown");
    expect(start()).toBeNull();
  });

  it("follows a check from queued to the output that the backend reports", async () => {
    execution = ready;
    await openTask();
    expect(status()).toHaveTextContent("Ready");
    await settle(30_000);
    expect(requested).toEqual([]);

    runs = [run(), run({ state: "provisioning" }), run({ state: "verifying" }), done()];
    fireEvent.click(start()!);
    await settle();
    expect(requested).toEqual([JSON.stringify({ kind: "connectivity_check" })]);
    expect(status()).toHaveTextContent("Queued");
    expect(start()).toBeDisabled();
    for (const label of ["Provisioning", "Running"]) {
      await settle(1_500);
      expect(status()).toHaveTextContent(label);
      expect(panel().queryByLabelText("stdout")).toBeNull();
      expect(row("Exit code")).toHaveTextContent("Not available");
    }
    await settle(1_500);
    expect(status()).toHaveTextContent("Completed");
    expect(panel().getByLabelText("stdout").textContent).toBe(OUTPUT);
    expect(row("Exit code")).toHaveTextContent("0");
    expect(row("Duration")).toHaveTextContent("1234 ms");
    expect(row("Sandbox")).toHaveTextContent("Deleted");

    const polls = () => calls.filter((call) => call.endsWith("/latest")).length;
    const before = polls();
    await settle(30_000);
    expect(polls()).toBe(before);
    expect(requested).toHaveLength(1);
  });

  it.each([
    [{ state: "failed", exit_code: 3, stderr: "boom", error_message: "A command failed." }, "Failed", "boom"],
    [{ state: "failed", exit_code: null, timed_out: true, stderr: "slow", error_message: "Too slow." }, "Timed out", "slow"],
  ] as const)("does not present a failure as success: %o", async (changes, label, stderr) => {
    execution = ready;
    runs = [done(changes)];
    await openTask("planning");
    expect(status()).toHaveTextContent(label);
    expect(panel().getByLabelText("stderr")).toHaveTextContent(stderr);
    expect(panel().getByText(changes.error_message)).toBeInTheDocument();
    expect(panel().queryByText("Completed")).toBeNull();
  });

  it("names the cause when no command ran", async () => {
    execution = ready;
    runs = [run({
      state: "failed", active: false, sandbox_state: "create_failed",
      sandbox_code: "sandbox_authentication_error", error_message: "The sandbox is not ready for commands.",
    })];
    await openTask();
    expect(panel().getByText(/Cause: sandbox_authentication_error/)).toBeInTheDocument();
    expect(panel().queryByLabelText("stdout")).toBeNull();
  });

  it("shows a refusal and stays without a result", async () => {
    execution = ready;
    refusal = "Sprites is not configured. Set SPRITES_TOKEN on the backend.";
    await openTask();
    fireEvent.click(start()!);
    await settle();
    expect(panel().getByRole("alert")).toHaveTextContent("SPRITES_TOKEN");
    expect(status()).toHaveTextContent("Ready");
    // The answer could also have been lost, so trying again must not start a second one.
    fireEvent.click(start()!);
    await settle();
    expect(keys[0]).toMatch(/^[0-9a-f]{32}$/);
    expect(keys).toEqual([keys[0], keys[0]]);
  });

  it("does not let an older read hide a requested check", async () => {
    execution = ready;
    let answer = () => {};
    slowRead = new Promise((resolve) => { answer = resolve; });
    await openTask();
    runs = [run(), done()];
    fireEvent.click(start()!);
    await settle();
    answer();
    slowRead = null;
    await settle();
    expect(status()).toHaveTextContent("Queued");
    await settle(1_500);
    expect(status()).toHaveTextContent("Completed");
  });

  it("offers to resume an interrupted check, and keeps watching a deletion", async () => {
    execution = ready;
    runs = [run({ state: "running", interrupted: true }), done({ sandbox_state: "deleting" }), done()];
    await openTask();
    expect(status()).toHaveTextContent("Interrupted");
    fireEvent.click(panel().getByRole("button", { name: "Resume check" }));
    await settle();
    expect(row("Sandbox")).toHaveTextContent("Being deleted");
    await settle(5_000);
    expect(row("Sandbox")).toHaveTextContent("Deleted");
  });

  // The backend changes both in one step, so the page must never show an old one for long.
  it.each([
    ["succeeded", "completed", "Completed", "Ready for review"],
    ["failed", "failed", "Failed", "Failed"],
    ["cancelled", "cancelled", "Cancelled", "Cancelled"],
  ] as const)("shows the task's new status when its run has %s", async (state, final, badge, stage) => {
    execution = ready;
    const coding = (changes: Partial<TaskExecution>) => run({ kind: "coding", active: true, ...changes });
    const detail = () => within(screen.getByRole("region", { name: "Selected task details" }));
    const badges = () => Array.from(document.querySelectorAll(".task-status")).map((item) => item.textContent);
    runs = [coding({ state: "running" })];
    await openTask("executing");
    expect(new Set(badges())).toEqual(new Set(["Executing"]));
    runs = [coding({ state: "verifying" })];
    tasks = [task("a", "testing", 1)];
    await settle(1_500);
    expect(new Set(badges())).toEqual(new Set(["Testing"]));
    runs = [coding({ state, active: false, sandbox_state: "deleted" })];
    tasks = [task("a", final, 2)];
    await settle(1_500);
    expect(new Set(badges())).toEqual(new Set([badge]));
    expect(detail().getByText("Execution", { selector: "dt" }).nextElementSibling).toHaveTextContent(stage);
  });

  it("does not present a planned task that was run as still being planned", async () => {
    execution = ready;
    runs = [run({ kind: "coding", state: "succeeded", active: false, sandbox_state: "deleted" })];
    await openTask("completed");
    expect(screen.queryByText(/Planning is in progress/)).toBeNull();
    expect(calls).toContain(`GET ${API}/tasks/a/plan`);
  });
});
