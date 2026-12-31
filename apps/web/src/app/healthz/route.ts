export const dynamic = "force-dynamic";

/** For the process supervisor. Open to everyone, so it says nothing but this. */
export function GET(): Response {
  return new Response("ok\n", { headers: { "Cache-Control": "no-store" } });
}
