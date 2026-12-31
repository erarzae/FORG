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
  let removeMany: ReturnType<typeof vi.fn>;
  let clearHistory: ReturnType<typeof vi.fn>;

  afterEach(() => cleanup());

  beforeEach(() => {
    remove = vi.fn().mockResolvedValue(undefined);
    removeMany = vi.fn().mockResolvedValue({ deleted: [], kept: [] });
    clearHistory = vi.fn().mockResolvedValue(1);
    useTasksMock.mockReturnValue({
      tasks: [active, terminal],
      loading: false,
      error: null,
      submit: vi.fn(),
      cancel: vi.fn(),
      refresh: vi.fn().mockResolvedValue(undefined),
      remove,
      removeMany,
      clearHistory,
    });
  });

  it("confirms individual deletion, sends it, and reports success", async () => {
    const user = userEvent.setup();
    render(<TaskWorkspace />);

    await user.click(
      screen.getByRole("button", { name: "Delete task: cancelled task terminal-1" }),
    );
    const dialog = screen.getByRole("alertdialog");
    expect(within(dialog).getByText("Delete this task?")).toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Delete task" }));

    await waitFor(() => expect(remove).toHaveBeenCalledWith("terminal-1"));
    expect(await screen.findByRole("status", { name: "" })).toHaveTextContent(
      "Task deleted.",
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
    // The dialog would cover the message.
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
  });

  it("deletes a queued task from the list without opening it", async () => {
    const user = userEvent.setup();
    render(<TaskWorkspace />);
    await user.click(screen.getByRole("button", { name: "Delete task: queued task active-1" }));
    expect(screen.getByRole("alertdialog")).toHaveTextContent("queued task active-1");
    await user.click(screen.getByRole("button", { name: "Delete task" }));
    await waitFor(() => expect(remove).toHaveBeenCalledWith("active-1"));
    expect(screen.getByText("Select a task to review its request and current state.")).toBeInTheDocument();
  });

  it.each(["Keep task", "Escape"])("deletes nothing after %s", async (way) => {
    const user = userEvent.setup();
    render(<TaskWorkspace />);
    await user.click(screen.getByRole("button", { name: "Delete task: queued task active-1" }));
    if (way === "Escape") await user.keyboard("{Escape}");
    else await user.click(screen.getByRole("button", { name: way }));
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
    expect(remove).not.toHaveBeenCalled();
  });

  it("does not offer to delete tasks that are being worked on", async () => {
    const busy = (["analyzing", "executing", "testing"] as const).map((status) => task("busy", status));
    useTasksMock.mockReturnValue({ ...useTasksMock(), tasks: busy.map((item, id) => ({ ...item, id: `${id}` })) });
    const user = userEvent.setup();
    render(<TaskWorkspace />);
    await user.click(screen.getByRole("button", { name: "Select" }));
    for (const button of screen.getAllByRole("button", { name: /^Delete task:/ })) expect(button).toBeDisabled();
    for (const box of screen.getAllByRole("checkbox")) expect(box).toBeDisabled();
    expect(screen.getByRole("button", { name: "Delete selected" })).toBeDisabled();
  });

  it("deletes the checked tasks together and reports what was kept", async () => {
    removeMany.mockResolvedValueOnce({
      deleted: ["terminal-1"],
      kept: [{ task_id: "active-1", reason: "Active tasks cannot be deleted." }],
    });
    const user = userEvent.setup();
    render(<TaskWorkspace />);
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Select" }));
    await user.click(screen.getByRole("checkbox", { name: "Select task: queued task active-1" }));
    expect(screen.getByText("1 selected")).toBeInTheDocument();
    await user.click(screen.getByRole("checkbox", { name: "Select all" }));
    await user.click(screen.getByRole("button", { name: "Delete selected" }));
    expect(removeMany).not.toHaveBeenCalled();
    await user.click(
      within(screen.getByRole("alertdialog")).getByRole("button", { name: "Delete 2 tasks" }),
    );
    await waitFor(() => expect(removeMany).toHaveBeenCalledWith(["active-1", "terminal-1"]));
    expect(await screen.findByText("1 task deleted.")).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent("1 task not deleted. Active tasks cannot be deleted.");
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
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
