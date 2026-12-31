import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import AdminPage from "@/app/admin/page";
import Home from "@/app/page";

const { withAuth } = vi.hoisted(() => ({ withAuth: vi.fn() }));
vi.mock("@workos-inc/authkit-nextjs", () => ({ withAuth, signOut: vi.fn() }));
vi.mock("next/navigation", () => ({
  notFound: () => {
    throw new Error("not found");
  },
  redirect: (path: string) => {
    throw new Error(`redirect ${path}`);
  },
}));

const SIGNED_IN = { user: { email: "dev@example.com" }, accessToken: "secret-token" };

/** The API's answer about the signed-in person; everything else stays offline. */
function answer(body: unknown, status = 200, reason?: string) {
  const api = vi.fn(async (input: string) => {
    if (!input.endsWith("/api/v1/me")) throw new TypeError("offline");
    return Response.json(body, { status, headers: reason ? { "X-FORG-Reason": reason } : {} });
  });
  vi.stubGlobal("fetch", api);
  return api;
}

const open = async (query = {}) => render(await Home({ searchParams: Promise.resolve(query) }));

beforeEach(() => vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("offline"))));
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("shows only the sign-in screen to visitors", async () => {
  withAuth.mockResolvedValue({ user: null });
  await open();
  expect(screen.getByRole("link", { name: "Continue with GitHub" })).toHaveAttribute("href", "/sign-in");
  expect(screen.queryByRole("navigation")).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(fetch).not.toHaveBeenCalled();
});

it("says when sign-in did not finish", async () => {
  withAuth.mockResolvedValue({ user: null });
  await open({ sign_in: "failed" });
  expect(screen.getByRole("alert")).toHaveTextContent("Sign-in did not finish");
});

it("shows the dashboard, the account and sign-out to signed-in users", async () => {
  withAuth.mockResolvedValue(SIGNED_IN);
  const api = answer({ has_access: true, is_admin: false });
  const { container } = await open();
  expect(screen.getByText("dev@example.com")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Sign out" })).toBeInTheDocument();
  expect(container.innerHTML).not.toContain("secret-token");
  expect(screen.queryByRole("link", { name: /accounts/ })).toBeNull();
  const [, init] = api.mock.calls[0] as unknown as [string, { headers: Record<string, string> }];
  expect(init.headers.Authorization).toBe("Bearer secret-token");
});

it("links administrators to the accounts page", async () => {
  withAuth.mockResolvedValue(SIGNED_IN);
  answer({ has_access: true, is_admin: true });
  await open();
  expect(screen.getByRole("link", { name: /accounts/ })).toHaveAttribute("href", "/admin");
});

it("asks for an invitation when the API says registration is closed", async () => {
  withAuth.mockResolvedValue(SIGNED_IN);
  answer({ has_access: false, is_admin: false });
  await open();
  expect(screen.queryByRole("navigation")).toBeNull();
  const api = vi.fn().mockResolvedValue(
    Response.json({ detail: "This invitation code is not valid for your GitHub account." }, { status: 400 }),
  );
  vi.stubGlobal("fetch", api);
  fireEvent.change(screen.getByLabelText("Invitation code"), { target: { value: " forg_abc " } });
  fireEvent.click(screen.getByRole("button", { name: "Use invitation" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("not valid for your GitHub account");
  expect(api.mock.calls[0][0]).toBe("/api/v1/invitations/redeem");
  expect(JSON.parse(api.mock.calls[0][1].body)).toEqual({ code: "forg_abc" });
  await waitFor(() => expect(screen.getByRole("button", { name: "Use invitation" })).toBeEnabled());
});

it.each([
  ["suspended", 403, "This account is suspended"],
  ["github_required", 403, "sign in with GitHub alone"],
  [undefined, 503, "Set the key."],
])("explains why the workspace is closed (%s)", async (reason, status, text) => {
  withAuth.mockResolvedValue(SIGNED_IN);
  answer({ detail: "Set the key." }, status, reason);
  await open();
  expect(screen.getByText(new RegExp(text))).toBeInTheDocument();
  expect(screen.queryByLabelText("Invitation code")).toBeNull();
  expect(screen.getByRole("button", { name: "Sign out" })).toBeInTheDocument();
});

it("opens the accounts page only for administrators", async () => {
  withAuth.mockResolvedValue({ user: null });
  await expect(AdminPage()).rejects.toThrow("redirect /");
  withAuth.mockResolvedValue(SIGNED_IN);
  answer({ has_access: true, is_admin: false });
  await expect(AdminPage()).rejects.toThrow("not found");
  answer({ detail: "x" }, 403, "suspended");
  await expect(AdminPage()).rejects.toThrow("redirect /");
  answer({ has_access: true, is_admin: true });
  render(await AdminPage());
  expect(screen.getByRole("heading", { name: "Accounts" })).toBeInTheDocument();
  expect(screen.queryByRole("heading", { name: "Invitations" })).toBeNull();
  cleanup();
  answer({ has_access: true, is_admin: true, signup_mode: "invite_only" });
  render(await AdminPage());
  expect(screen.getByRole("heading", { name: "Invitations" })).toBeInTheDocument();
});
