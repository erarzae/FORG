/**
 * Hands GitHub's answer to the API as the signed-in user, who must be the one that started.
 * Returns where the browser goes next: a page of FORG, or GitHub's installation page.
 */
export async function finishGitHubConnection(
  query: URLSearchParams,
  accessToken: string | undefined,
  apiUrl: string | undefined,
): Promise<string> {
  const done = (result: string) => `/github/done?result=${result}`;
  if (query.get("error") === "access_denied") return done("cancelled");
  const code = query.get("code");
  const state = query.get("state");
  if (!code || !state || !accessToken || !apiUrl) return done("failed");
  try {
    const response = await fetch(`${apiUrl.replace(/\/+$/, "")}/api/v1/github/callback`, {
      method: "POST",
      headers: {
        Accept: "application/json",
        Authorization: `Bearer ${accessToken}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ code, state }),
      cache: "no-store",
      redirect: "manual",
      signal: AbortSignal.timeout(60_000),
    });
    if (!response.ok) return done("failed");
    const { install_url: next } = (await response.json()) as { install_url?: unknown };
    return typeof next === "string" && next.startsWith("https://github.com/apps/")
      ? next
      : done("connected");
  } catch {
    return done("failed");
  }
}
