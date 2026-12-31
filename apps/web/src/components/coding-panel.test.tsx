import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ExecutionPanel } from "@/components/execution-panel";
import { useTaskExecution } from "@/hooks/use-execution";
import type { CodingApproval, CodingDetail, ForgTask, TaskExecution } from "@/lib/api/client";

const BASE = "/api/v1/tasks/a";
const DIGEST = `sha256:${"a".repeat(64)}`;
const plan = { id: "a", description: "Use port 2", status: "planning", repository_id: "r",
  created_at: "2026-05-01T12:00:00Z", updated_at: "2026-05-01T12:00:00Z", error: null } as ForgTask;

function run(changes: Partial<TaskExecution> = {}): TaskExecution {
  return {
    id: "run-1", task_id: "a", kind: "coding", state: "running", message: "Making the changes.",
    round: 0, max_rounds: 2, active: true, interrupted: false, command: null,
    sandbox_provider: null, sandbox_state: null, sandbox_code: null, requested_at: null,
    started_at: null, completed_at: null, exit_code: null, stdout: null, stderr: null,
    output_truncated: null, timed_out: false, duration_ms: null, error_code: null,
    error_message: null, ...changes,
  };
}
const over = (changes: Partial<TaskExecution> = {}) =>
  run({ state: "succeeded", active: false, sandbox_state: "deleted", ...changes });
const approval: CodingApproval = {
  revision: 1, digest: DIGEST, permitted_files: ["lib/port.js", "server.js"],
  allow_deletion: false, max_repairs: 1, checks: [{ argv: ["npm", "run", "test"], working_directory: "web", kind: "test" }],
  timeout_seconds: 120, plan_summary: "Change the port",
  task_description: "Use port 2", repository: "ada/shop", branch: "main", commit: "0a03f8fd3fdda038",
  approved_by_user_id: "ada", approved_at: "2026-05-01T12:00:00Z",
};
const check = { argv: ["npm", "run", "test"], working_directory: ".", kind: "test" as const, passed: true, exit_code: 0, timed_out: false,
  duration_ms: 5, stdout: "ok 1", stderr: "", output_truncated: false };
const result = {
  outcome: "ready_for_review" as const, summary: "Moved the port.", model: "scripted", rounds: 1,
  files: [{ path: "server.js", action: "modified" as const }],
  diff: "--- a/server.js\n+++ b/server.js\n@@ -1 +1 @@\n-port = 1\n+port = 2 <script>\n",
  verification: "checks" as const, missing_dependencies: [] as string[],
  checks: [check], side_effects: [], created_by_checks: 0,
};

let latest: TaskExecution | null;
let detail: CodingDetail | null;
let sent: { call: string; body: unknown; key: string | null }[];
let lost: boolean;

beforeEach(() => {
  vi.useFakeTimers();
  latest = null;
  detail = null;
  sent = [];
  lost = false;
  vi.stubGlobal("fetch", async (path: string, init?: RequestInit) => {
    const call = `${init?.method ?? "GET"} ${path}`;
    const reply = (body: unknown, status = 200) =>
      ({ ok: status < 400, status, headers: new Headers(), json: async () => body });
    if (init?.method === "POST") {
      const key = new Headers(init.headers).get("Idempotency-Key");
      sent.push({ call, body: init.body ? JSON.parse(String(init.body)) : null, key });
    }
    if (call === `GET ${BASE}/executions/latest`) return latest ? reply(latest) : reply({}, 404);
    if (call === `GET ${BASE}/coding`) return detail ? reply(detail) : reply({}, 404);
    if (call === `GET ${BASE}/coding/proposal`) {
      return reply({
        files: ["server.js"], excluded_files: [".env"], syntax_files: ["server.js"],
        repository: {
          projects: [{
            root: "web", ecosystem: "JavaScript/TypeScript", languages: ["TypeScript"],
            frameworks: ["React"], build_systems: ["Vite"], package_manager: "pnpm",
            manifests: [], lockfiles: [], entry_points: [], dependencies: "missing",
            missing_dependencies: ["vite"], problems: ["package.json is odd."],
          }],
          not_executable: ["Go"],
        },
        checks: [
          { argv: ["npm", "run", "test"], working_directory: "web", kind: "test", needs: [], selected: true },
          { argv: ["npm", "run", "build"], working_directory: "web", kind: "build", needs: ["vite"], selected: false },
        ],
      });
    }
    if (call === `POST ${BASE}/coding/specification`) {
      return reply({ ...approval, approved_at: null, approved_by_user_id: null });
    }
    if (call === `POST ${BASE}/executions`) {
      if (lost) throw new TypeError("Failed to fetch");
      latest = run();
      return reply(latest, 202);
    }
    if (call === `POST ${BASE}/executions/run-1/cancel`) {
      latest = run({ state: "cancelling", message: "Stopping." });
      return reply(latest);
    }
    throw new Error(`Unexpected request: ${call}`);
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

const settle = (time = 0) => act(async () => { await vi.advanceTimersByTimeAsync(time); });

function Panel({ allowed = true, unlocked = true, task = plan }: { allowed?: boolean; unlocked?: boolean; task?: ForgTask }) {
  const { execution, requesting, error, request, show } = useTaskExecution(task.id);
  return (
    <ExecutionPanel
      task={task}
      status={{ state: "ready", provider: "sprites", message: "Enabled.", allowed, may_check: allowed, connected_repositories: unlocked }}
      execution={execution}
      requesting={requesting}
      error={error}
      onRequest={() => void request()}
      onExecution={show}
    />
  );
}

async function click(name: string) {
  fireEvent.click(screen.getByRole("button", { name }));
  await settle();
}

describe("code changes", () => {
  it("runs only what was reviewed and approved, and shows the changes", async () => {
    render(<Panel />);
    await settle();
    await click("Prepare code changes");
    expect(screen.getByText(/TypeScript, React, Vite with pnpm/)).toBeInTheDocument();
    expect(screen.getByText(/needs a dependency strategy to test or build it/)).toBeInTheDocument();
    expect(screen.getByText(/Go: recognised, but FORG cannot run it yet/)).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: /npm run build/ })).toBeDisabled();
    expect(screen.getByText(/Requires a dependency strategy. Missing: vite/)).toBeInTheDocument();
    expect(screen.getByText(/never changes these planned files: .env/)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/Files FORG may change/), {
      target: { value: "server.js\n lib/port.js \n\nserver.js" },
    });
    await click("Review before approving");
    expect(sent.map((item) => item.call)).toEqual([`POST ${BASE}/coding/specification`]);
    expect(sent[0].body).toEqual({
      files: ["server.js", "lib/port.js"], allow_deletion: false, max_repairs: 2,
      check_syntax: true, checks: [{ argv: ["npm", "run", "test"], working_directory: "web" }],
    });

    const shown = within(screen.getByRole("region", { name: "Approval" }));
    expect(shown.getByText("lib/port.js")).toBeInTheDocument();
    expect(shown.getByText("npm run test (in web)")).toBeInTheDocument();
    expect(shown.getByText(/one billable Fly.io Sprite/)).toBeInTheDocument();
    await click("Approve and run");
    expect(sent[1].body).toEqual({ kind: "coding", approved_digest: DIGEST });
    expect(screen.getByRole("status", { name: "Progress" })).toHaveTextContent("Making the changes.");
    expect(screen.queryByRole("button", { name: "Approve and run" })).toBeNull();

    latest = over();
    detail = { execution: latest, approval, result };
    await settle(1_500);
    await settle();
    expect(screen.getAllByText(/Ready for review/).length).toBeGreaterThan(0);
    expect(screen.queryByText(/Completed/)).toBeNull();
    expect(screen.getByText("+port = 2 <script>")).toHaveClass("added");
    expect(screen.getByText("-port = 1")).toHaveClass("removed");
    expect(screen.getByText("+++ b/server.js")).not.toHaveClass("added");
    expect(screen.getByText(/Approved by account ada/)).toBeInTheDocument();
    expect(screen.getByText(/nothing was sent to GitHub/)).toBeInTheDocument();
  });

  it("repeats a request with a lost answer without starting a second run", async () => {
    render(<Panel />);
    await settle();
    await click("Prepare code changes");
    await click("Review before approving");
    lost = true;
    await click("Approve and run");
    expect(screen.getByRole("alert")).toHaveTextContent("Failed to fetch");
    lost = false;
    await click("Approve and run");
    const keys = sent.filter((item) => item.call.endsWith("/executions")).map((item) => item.key);
    expect(keys[0]).toMatch(/^[0-9a-f]{32}$/);
    expect(keys).toEqual([keys[0], keys[0]]);
  });

  it("stops a run", async () => {
    latest = run();
    render(<Panel />);
    await settle();
    await click("Stop and delete the sandbox");
    expect(sent.map((item) => item.call)).toEqual([`POST ${BASE}/executions/run-1/cancel`]);
    expect(screen.getByRole("status", { name: "Progress" })).toHaveTextContent("Stopping.");
    expect(screen.queryByRole("button", { name: "Stop and delete the sandbox" })).toBeNull();
  });

  it("does not present failed checks as success", async () => {
    latest = over({ state: "failed", error_code: "checks_failed", error_message: "Checks failed." });
    detail = {
      execution: latest,
      approval,
      result: { ...result, outcome: "checks_failed", checks: [{ ...check, passed: false, exit_code: 1, stderr: "boom" }] },
    };
    render(<Panel />);
    await settle();
    expect(screen.getByText("The approved checks did not pass")).toBeInTheDocument();
    expect(screen.getByText(/failed with exit code 1/)).toBeInTheDocument();
    expect(screen.getByText(/boom/)).toBeInTheDocument();
    expect(screen.queryByText(/Ready for review/)).toBeNull();
  });

  it("shows what the agent did inside the Sprite", async () => {
    latest = over();
    detail = { execution: latest, approval, result: { ...result, agent: {
      connectors: [{ service: "github", state: "restricted" }, { service: "model", state: "ready" }],
      steps: [{ action: "edit_file", path: "server.js", ok: true }, { action: "write_file", path: null, ok: false }],
      model_calls: 3, github_calls: 0,
    } } };
    render(<Panel />);
    await settle();
    expect(screen.getByText(/worked inside the Sprite: 2 steps, 3 model calls/)).toBeInTheDocument();
    expect(screen.getByText("Model connector: used without a key in the Sprite")).toBeInTheDocument();
    expect(screen.getByText("GitHub connector: not used (restricted)")).toBeInTheDocument();
    expect(screen.getByText(/write file/)).toHaveTextContent("refused");
  });

  it("keeps the review when something else ran later", async () => {
    latest = over({ id: "run-2", kind: "connectivity_check", exit_code: 0 });
    detail = { execution: over(), approval, result };
    render(<Panel />);
    await settle();
    expect(screen.getByText("Moved the port.")).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("Completed");
  });

  it.each([
    ["syntax_only", "only the syntax was checked"],
    ["partial", "the checks that need no packages passed"],
    ["none", "no check applied to these changes"],
  ] as const)("does not claim more than was checked: %s", async (verification, text) => {
    latest = over();
    detail = {
      execution: latest,
      approval,
      result: {
        ...result, verification, missing_dependencies: ["vite", "react"],
        checks: [{ ...check, argv: ["node", "--check", "a.js"], kind: "syntax" as const }],
      },
    };
    render(<Panel />);
    await settle();
    expect(screen.getByText(`Ready for review: ${text}`)).toBeInTheDocument();
    expect(screen.getByText(/not fully tested or built: it needs 2 packages/)).toBeInTheDocument();
    expect(screen.getByText(/no syntax errors/)).toBeInTheDocument();
    expect(screen.queryByText(/approved checks passed/)).toBeNull();
  });

  it("explains that connected repositories are locked and offers no way to start", async () => {
    render(<Panel unlocked={false} />);
    await settle();
    expect(screen.getByText(/Disabled for connected repositories/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /code changes/ })).toBeNull();
    // The connectivity check sends no repository, so it stays available.
    expect(screen.getByRole("button", { name: "Run connectivity check" })).toBeEnabled();
  });

  it("lets others review, but not start", async () => {
    detail = { execution: over(), approval, result };
    render(<Panel allowed={false} />);
    await settle();
    expect(screen.getByText("Moved the port.")).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("needs a plan and a repository", async () => {
    render(<Panel task={{ ...plan, repository_id: null }} />);
    await settle();
    expect(screen.queryByRole("region", { name: "Code changes" })).toBeNull();
  });

  const as = (status: ForgTask["status"]) => ({ ...plan, status });

  it.each(["completed", "failed"] as const)("keeps the review and offers another run: %s", async (status) => {
    latest = over(status === "failed" ? { state: "failed", error_code: "checks_failed" } : {});
    detail = { execution: latest, approval, result };
    render(<Panel task={as(status)} />);
    await settle();
    expect(screen.getByText("Moved the port.")).toBeInTheDocument();
    await click("Prepare another run");
    expect(screen.getByRole("button", { name: "Review before approving" })).toBeEnabled();
  });

  it("keeps the review of a cancelled task, which is final", async () => {
    latest = over({ state: "cancelled" });
    detail = { execution: latest, approval, result: null };
    render(<Panel task={as("cancelled")} />);
    await settle();
    expect(screen.getByText("The last run was stopped")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /run|code changes/ })).toBeNull();
  });

  it.each(["executing", "testing"] as const)("follows a run while the task is %s", async (status) => {
    latest = run();
    render(<Panel task={as(status)} />);
    await settle();
    expect(screen.getByRole("status", { name: "Progress" })).toHaveTextContent("Making the changes.");
    expect(screen.getByText(/Stopping also cancels the task/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Prepare/ })).toBeNull();
  });

  it("offers nothing for a task whose planning failed", async () => {
    render(<Panel task={as("failed")} />);
    await settle();
    expect(screen.queryByRole("region", { name: "Code changes" })).toBeNull();
  });

  it("does not take the agent's own tests for proof", async () => {
    latest = over();
    detail = { execution: latest, approval, result: {
      ...result, test_author: "agent", untested_requirements: ["Refuse text."],
      agent: { connectors: [], steps: [], model_calls: 1, github_calls: 0, model_tokens: 12_345,
        later_version_failed: true, dropped_tests: ["assert(sum(1, 2) === 3);"], cases: [
          { requirement: 1, kind: "valid", case: "A number", tested: true },
          { requirement: 2, kind: "wrong_type", case: "Some text", tested: false },
        ] },
    } };
    render(<Panel task={as("completed")} />);
    await settle();
    expect(screen.getByText(/not that every requirement is met/)).toBeInTheDocument();
    expect(screen.getByText("Refuse text.")).toBeInTheDocument();
    expect(screen.getByText(/1 of 2 have a test/)).toBeInTheDocument();
    expect(screen.getByText(/Some text/)).toHaveTextContent("wrong type) — not tested");
    expect(screen.getByText(/a later one failed the checks/)).toBeInTheDocument();
    expect(screen.getByText(/12,345 tokens/)).toBeInTheDocument();
    expect(screen.getByText("assert(sum(1, 2) === 3);")).toBeInTheDocument();
  });

  it("says nothing about the agent's tests if the repository's own ones ran", async () => {
    latest = over();
    detail = { execution: latest, approval, result: { ...result, test_author: "repository" } };
    render(<Panel task={as("completed")} />);
    await settle();
    expect(screen.queryByText(/not that every requirement is met/)).toBeNull();
    expect(screen.queryByText("Requirements without a test")).toBeNull();
  });
});
