export type Access =
  | { state: "open"; isAdmin: boolean; inviteOnly: boolean }
  | { state: "invitation_required" | "suspended" | "github_required" }
  | { state: "unavailable"; detail: string };

/**
 * Asks the API what the signed-in person may see. This only chooses the screen: the API
 * decides again for every request, whatever is shown.
 */
export async function getAccess(
  accessToken: string,
  apiUrl: string | undefined,
): Promise<Access> {
  let response: Response;
  let body: {
    has_access?: unknown;
    is_admin?: unknown;
    signup_mode?: unknown;
    detail?: unknown;
  } | null;
  try {
    response = await fetch(`${apiUrl?.replace(/\/+$/, "")}/api/v1/me`, {
      headers: { Accept: "application/json", Authorization: `Bearer ${accessToken}` },
      cache: "no-store",
      redirect: "manual",
      signal: AbortSignal.timeout(20_000),
    });
    body = await response.json().catch(() => null);
  } catch {
    return { state: "unavailable", detail: "The FORG API could not be reached." };
  }
  if (response.ok) {
    return body?.has_access === true
      ? {
          state: "open",
          isAdmin: body.is_admin === true,
          inviteOnly: body.signup_mode === "invite_only",
        }
      : { state: "invitation_required" };
  }
  const reason = response.headers.get("x-forg-reason");
  if (reason === "suspended" || reason === "github_required") return { state: reason };
  return {
    state: "unavailable",
    detail:
      typeof body?.detail === "string"
        ? body.detail
        : `The FORG API answered with HTTP ${response.status}.`,
  };
}
