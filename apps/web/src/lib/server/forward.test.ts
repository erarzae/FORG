// @vitest-environment node
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { forwardToApi } from "@/lib/server/forward";

const API = "http://127.0.0.1:8000";
const TOKEN = "access-token";
const upstream = vi.fn();

function request(path: string, init: RequestInit = {}, origin: string | null = "http://localhost:3000") {
  const headers = new Headers(init.headers);
  headers.set("host", "localhost:3000");
  if (origin) headers.set("origin", origin);
  return new Request(`http://localhost:3000${path}`, { ...init, headers });
}

beforeEach(() => {
  upstream.mockReset().mockImplementation(async () => Response.json({ ok: true }));
  vi.stubGlobal("fetch", upstream);
});
afterEach(() => vi.unstubAllGlobals());

describe("forwardToApi", () => {
  it("adds the token and keeps the path, query, method and body", async () => {
    const response = await forwardToApi(
      request("/api/v1/tasks?limit=5", {
        method: "POST",
        body: '{"description":"x"}',
        headers: {
          "Content-Type": "application/json",
          "Idempotency-Key": "key-1",
          "X-Forwarded-For": "203.0.113.9",
        },
      }),
      TOKEN,
      `${API}/`,
    );

    const [url, init] = upstream.mock.calls[0];
    expect(url).toBe(`${API}/api/v1/tasks?limit=5`);
    expect(init.method).toBe("POST");
    expect(init.headers.get("authorization")).toBe(`Bearer ${TOKEN}`);
    expect(init.headers.get("content-type")).toBe("application/json");
    expect(await new Response(init.body).text()).toBe('{"description":"x"}');
    expect(init.headers.get("idempotency-key")).toBe("key-1");
    expect(init.headers.get("x-forwarded-for")).toBe("203.0.113.9");
    expect(init.redirect).toBe("manual");
    expect(await response.json()).toEqual({ ok: true });
  });

  it("does not pass on cookies or an identity supplied by the browser", async () => {
    await forwardToApi(
      request("/api/v1/me", {
        headers: { Cookie: "wos-session=sealed", Authorization: "Bearer other", "X-User-Id": "user_2" },
      }),
      TOKEN,
      API,
    );
    const sent = Array.from(upstream.mock.calls[0][1].headers.keys()).sort();
    expect(sent).toEqual(["accept", "authorization"]);
    expect(upstream.mock.calls[0][1].headers.get("authorization")).toBe(`Bearer ${TOKEN}`);
  });

  it("refuses callers without a session, without contacting the API", async () => {
    const response = await forwardToApi(request("/api/v1/tasks"), undefined, API);
    expect(response.status).toBe(401);
    expect(upstream).not.toHaveBeenCalled();
  });

  it.each(["https://evil.example", "http://localhost:5173", "null", null])(
    "refuses a change requested by %s",
    async (origin) => {
      const response = await forwardToApi(
        request("/api/v1/tasks", { method: "DELETE" }, origin), TOKEN, API,
      );
      expect(response.status).toBe(403);
      expect(upstream).not.toHaveBeenCalled();
    },
  );

  it("passes on the API's error but not its cookies or the token", async () => {
    upstream.mockResolvedValue(
      Response.json({ detail: "No." }, { status: 409, headers: { "Set-Cookie": "a=b", "Retry-After": "3" } }),
    );
    const response = await forwardToApi(request("/api/v1/tasks"), TOKEN, API);
    expect(response.status).toBe(409);
    expect(response.headers.get("retry-after")).toBe("3");
    expect(response.headers.get("set-cookie")).toBeNull();
    expect(JSON.stringify(Array.from(response.headers)) + (await response.text())).not.toContain(TOKEN);
  });

  it("says so when the API is down or its address is missing", async () => {
    upstream.mockRejectedValue(new TypeError(`failed with ${TOKEN}`));
    const down = await forwardToApi(request("/api/v1/health"), TOKEN, API);
    expect(down.status).toBe(502);
    expect(await down.text()).not.toContain(TOKEN);
    expect((await forwardToApi(request("/api/v1/health"), TOKEN, undefined)).status).toBe(503);
  });
});
