// The address is only used for limits. Next.js fills it in, but keeps one that the caller
// sent, so it is trustworthy only behind a proxy that overwrites it.
const REQUEST_HEADERS = ["content-type", "idempotency-key", "x-forwarded-for"];
const RESPONSE_HEADERS = ["content-type", "retry-after", "x-forg-reason"];

function problem(status: number, detail: string): Response {
  return Response.json({ detail }, { status, headers: { "Cache-Control": "no-store" } });
}

/** Browsers send Origin with every request that can change something. */
function fromThisSite(request: Request): boolean {
  if (request.method === "GET" || request.method === "HEAD") return true;
  try {
    return new URL(request.headers.get("origin") ?? "").host === request.headers.get("host");
  } catch {
    return false;
  }
}

/**
 * Sends a dashboard request to the FORG API as the signed-in user. The access token is
 * added here, on the server, so scripts in the page never see it.
 */
export async function forwardToApi(
  request: Request,
  accessToken: string | undefined,
  apiUrl: string | undefined,
): Promise<Response> {
  // Other localhost ports count as the same site, so the cookie alone is not enough.
  if (!fromThisSite(request)) return problem(403, "This request did not come from FORG.");
  if (!accessToken) {
    return problem(401, "Your session has ended. Reload the page to sign in again.");
  }
  if (!apiUrl) return problem(503, "NEXT_PUBLIC_API_URL is not configured.");

  const { pathname, search } = new URL(request.url);
  const headers = new Headers({
    Accept: "application/json",
    Authorization: `Bearer ${accessToken}`,
  });
  for (const name of REQUEST_HEADERS) {
    const value = request.headers.get(name);
    if (value) headers.set(name, value);
  }

  let response: Response;
  try {
    response = await fetch(`${apiUrl.replace(/\/+$/, "")}${pathname}${search}`, {
      method: request.method,
      headers,
      body: request.body,
      // Needed to stream a body; missing from the DOM types.
      ...(request.body ? { duplex: "half" } : {}),
      cache: "no-store",
      // Never carry the token to another address.
      redirect: "manual",
      signal: request.signal,
    });
  } catch {
    return problem(502, "The FORG API could not be reached.");
  }
  const replyHeaders = new Headers({ "Cache-Control": "no-store" });
  for (const name of RESPONSE_HEADERS) {
    const value = response.headers.get(name);
    if (value) replyHeaders.set(name, value);
  }
  return new Response(response.body, { status: response.status, headers: replyHeaders });
}
