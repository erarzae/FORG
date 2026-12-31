import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { AdminConsole } from "@/components/admin-console";

const base = {
  created_at: "2026-12-01T10:00:00Z",
  last_seen_at: null,
  has_access: true,
  is_admin: false,
  status: "active",
  status_changed_at: null,
  status_reason: null,
  task_count: 2,
  repository_count: 1,
  execution_count: 0,
  last_task_at: null,
};
let accounts: Record<string, unknown>[];
let read: string[];
let sent: { path: string; body: unknown }[];
let reply: { status: number; body: unknown };

beforeEach(() => {
  accounts = [
    { ...base, id: "u1", github_user_id: "1001", email: "admin@example.com", is_admin: true },
    { ...base, id: "u2", github_user_id: "2002", email: "alice@example.com" },
  ];
  sent = [];
  read = [];
  reply = { status: 200, body: { executions_cancelled: 1, sessions_revoked: 2 } };
  vi.stubGlobal("fetch", async (input: string, init?: RequestInit) => {
    const { pathname, searchParams } = new URL(input, "http://forg.test");
    if (init?.method === "POST") {
      sent.push({ path: pathname, body: init.body ? JSON.parse(String(init.body)) : null });
      return reply.body === null
        ? new Response(null, { status: 204 })
        : Response.json(reply.body, { status: reply.status });
    }
    read.push(pathname);
    const page = (items: unknown[], total = items.length) => Response.json({ items, total });
    const offset = Number(searchParams.get("offset"));
    if (pathname.endsWith("/admin/accounts")) return page(accounts.slice(offset, offset + 2), accounts.length);
    if (pathname.endsWith("/admin/invitations")) {
      const invitation = { github_user_id: "3003", created_by: "u1", created_at: base.created_at, redeemed_at: null, revoked_at: null };
      return page([
        { ...invitation, id: "i1", github_login: "bob-gh", expires_at: "2999-01-01T00:00:00Z" },
        { ...invitation, id: "i2", github_login: "old-gh", expires_at: "2020-01-01T00:00:00Z" },
      ]);
    }
    if (pathname.endsWith("/admin/audit")) {
      return page([
        {
          id: 1, at: base.created_at, kind: "admin", action: "account.reinstated",
          actor_user_id: "u1", target_user_id: "u2", detail: { reason: "Resolved" },
        },
      ]);
    }
    throw new TypeError("offline");
  });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const open = async (inviteOnly = false) => {
  render(<AdminConsole email="admin@example.com" inviteOnly={inviteOnly} signOut={async () => {}} />);
  await screen.findByRole("button", { name: "Suspend alice@example.com" });
};

it("has nothing about invitations while registration is public", async () => {
  await open();
  expect(screen.getByRole("heading", { name: "Audit history" })).toBeInTheDocument();
  expect(document.body.textContent).not.toMatch(/invit/i);
  expect(read.some((path) => path.includes("invitations"))).toBe(false);
});

it("shows accounts and who did what", async () => {
  await open();
  expect(screen.getAllByText(/GitHub ID 2002/)).toHaveLength(1);
  expect(screen.getAllByText(/2 tasks · 1 repository · 0 executions/)).toHaveLength(2);
  expect(screen.getByText(/by admin@example.com · account alice@example.com/)).toBeInTheDocument();
  expect(screen.getByText("reason: Resolved")).toBeInTheDocument();
  // Administrators come from the configuration, so there is nothing to press for them.
  expect(screen.queryByRole("button", { name: "Suspend admin@example.com" })).toBeNull();
});

it("suspends only after a reason and a confirmation", async () => {
  await open();
  fireEvent.click(screen.getByRole("button", { name: "Suspend alice@example.com" }));
  const dialog = screen.getByRole("alertdialog");
  const confirm = within(dialog).getByRole("button", { name: "Suspend account" });
  expect(confirm).toBeDisabled();
  fireEvent.click(within(dialog).getByRole("button", { name: "Keep as it is" }));
  expect(sent).toEqual([]);

  fireEvent.click(screen.getByRole("button", { name: "Suspend alice@example.com" }));
  fireEvent.change(screen.getByLabelText(/Reason/), { target: { value: " Spam " } });
  accounts[1] = { ...accounts[1], status: "suspended", status_changed_at: base.created_at, status_reason: "Spam" };
  fireEvent.click(screen.getByRole("button", { name: "Suspend account" }));
  expect(await screen.findByText(/1 execution was told to stop and 2 sessions were ended/)).toBeInTheDocument();
  expect(sent).toEqual([{ path: "/api/v1/admin/accounts/u2/suspend", body: { reason: "Spam" } }]);
  expect(await screen.findByRole("button", { name: "Reinstate alice@example.com" })).toBeInTheDocument();
});

it("says when the sessions could not be ended", async () => {
  await open();
  reply.body = { executions_cancelled: 0, sessions_revoked: null };
  fireEvent.click(screen.getByRole("button", { name: "Suspend alice@example.com" }));
  fireEvent.change(screen.getByLabelText(/Reason/), { target: { value: "Spam" } });
  fireEvent.click(screen.getByRole("button", { name: "Suspend account" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("WorkOS could not be reached");
});

it("keeps the dialog open when the change is refused", async () => {
  await open();
  reply = { status: 409, body: { detail: "Administrators cannot be suspended here." } };
  fireEvent.click(screen.getByRole("button", { name: "Suspend alice@example.com" }));
  fireEvent.change(screen.getByLabelText(/Reason/), { target: { value: "x" } });
  fireEvent.click(screen.getByRole("button", { name: "Suspend account" }));
  expect(await within(screen.getByRole("alertdialog")).findByRole("alert")).toHaveTextContent("cannot be suspended");
});

it("shows a new invitation code once and can revoke open ones in invite-only mode", async () => {
  await open(true);
  expect(await screen.findByText("expired")).toBeInTheDocument();
  reply = { status: 201, body: { invitation: { github_login: "carol" }, code: "forg_code" } };
  fireEvent.change(screen.getByLabelText("GitHub username"), { target: { value: "carol" } });
  fireEvent.click(screen.getByRole("button", { name: "Invite" }));
  expect(await screen.findByText("forg_code")).toBeInTheDocument();
  expect(sent[0]).toEqual({
    path: "/api/v1/admin/invitations",
    body: { github_username: "carol", expires_in_days: 7 },
  });
  reply = { status: 204, body: null };
  fireEvent.click(screen.getByRole("button", { name: "Revoke the invitation of bob-gh" }));
  expect(await screen.findByText("The invitation of bob-gh no longer works.")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Revoke the invitation of old-gh" })).toBeNull();
});

it("loads further pages", async () => {
  accounts.push({ ...base, id: "u3", github_user_id: "3003", email: "bob@example.com" });
  await open();
  expect(screen.queryByText("bob@example.com")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Show more" }));
  expect(await screen.findByText("bob@example.com")).toBeInTheDocument();
  await waitFor(() => expect(screen.queryByRole("button", { name: "Show more" })).toBeNull());
});
