import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { TaskWorkspace } from "@/components/task-workspace";
import type { ForgTask } from "@/lib/api/client";

const { useTasksMock } = vi.hoisted(() => ({
  useTasksMock: vi.fn(),
}));

vi.mock("@/hooks/use-tasks", () => ({
  useTasks: useTasksMock,
}));

function task(id: string, status: ForgTask["status"]): ForgTask {
  return {
    id,
    description: `${status} task ${id}`,
    status,
    created_at: "2026-05-01T12:00:00Z",
    updated_at: "2026-05-01T12:00:00Z",
    error: null,
  };
}

describe("TaskWorkspace history deletion", () => {
  const active = task("active-1", "queued");
  const terminal = task("terminal-1", "cancelled");
  let remove: ReturnType<typeof vi.fn>;
  let clearHistory: ReturnType<typeof vi.fn>;

  afterEach(() => cleanup());

  beforeEach(() => {
    remove = vi.fn().mockResolvedValue(undefined);
    clearHistory = vi.fn().mockResolvedValue(1);
    useTasksMock.mockReturnValue({
      tasks: [active, terminal],
      loading: false,
      error: null,
      submit: vi.fn(),
      cancel: vi.fn(),
      refresh: vi.fn().mockResolvedValue(undefined),
      remove,
      clearHistory,
    });
  });

  it("confirms individual deletion, sends it, and reports success", async () => {
    const user = userEvent.setup();
    render(<TaskWorkspace />);

    expect(
      screen.queryByRole("button", { name: "Delete task: queued task active-1" }),
    ).not.toBeInTheDocument();
    await user.click(
      screen.getByRole("button", { name: "Delete task: cancelled task terminal-1" }),
    );
    const dialog = screen.getByRole("alertdialog");
    expect(within(dialog).getByText("Delete this task?")).toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Delete task" }));

    await waitFor(() => expect(remove).toHaveBeenCalledWith("terminal-1"));
    expect(await screen.findByRole("status", { name: "" })).toHaveTextContent(
      "Task history deleted.",
    );
  });

  it("confirms clear history and leaves active task history present", async () => {
    const user = userEvent.setup();
    render(<TaskWorkspace />);

    await user.click(
      within(screen.getByRole("region", { name: "Task history" }))
        .getByRole("button", { name: "Clear history" }),
    );
    const dialog = screen.getByRole("alertdialog");
    expect(within(dialog).getByText(/all completed, failed, and cancelled tasks/i)).toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Clear history" }));

    await waitFor(() => expect(clearHistory).toHaveBeenCalledOnce());
    expect(screen.getByText("1 historical task deleted.")).toBeInTheDocument();
    expect(
      within(screen.getByRole("region", { name: "Task history" })).getByText(
        "queued task active-1",
      ),
    ).toBeInTheDocument();
  });

  it("shows API failure and retains the task without optimistic removal", async () => {
    remove.mockRejectedValueOnce(new Error("Active tasks cannot be deleted."));
    const user = userEvent.setup();
    render(<TaskWorkspace />);

    await user.click(
      screen.getByRole("button", { name: "Delete task: cancelled task terminal-1" }),
    );
    await user.click(
      within(screen.getByRole("alertdialog")).getByRole("button", {
        name: "Delete task",
      }),
    );

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Active tasks cannot be deleted.",
    );
    expect(
      within(screen.getByRole("region", { name: "Task history" })).getByText(
        "cancelled task terminal-1",
      ),
    ).toBeInTheDocument();
    expect(remove).toHaveBeenCalledOnce();
  });

  it("does not issue duplicate requests while a delete is pending", async () => {
    let resolveDelete: (() => void) | undefined;
    remove.mockReturnValueOnce(
      new Promise<void>((resolve) => {
        resolveDelete = resolve;
      }),
    );
    render(<TaskWorkspace />);
    fireEvent.click(
      screen.getByRole("button", { name: "Delete task: cancelled task terminal-1" }),
    );
    const confirm = screen.getByRole("button", { name: "Delete task" });
    fireEvent.click(confirm);
    fireEvent.click(confirm);

    await waitFor(() => expect(remove).toHaveBeenCalledOnce());
    resolveDelete?.();
  });
});
