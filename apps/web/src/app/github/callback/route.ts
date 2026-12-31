import { withAuth } from "@workos-inc/authkit-nextjs";
import { type NextRequest, NextResponse } from "next/server";
import { finishGitHubConnection } from "@/lib/server/github-callback";
import { publicOrigin } from "@/lib/server/origin";

/** Where GitHub returns after someone authorizes the FORG App. Not related to signing in. */
export async function GET(request: NextRequest): Promise<Response> {
  const { accessToken } = await withAuth();
  const next = await finishGitHubConnection(
    request.nextUrl.searchParams,
    accessToken,
    process.env.NEXT_PUBLIC_API_URL,
  );
  const response = NextResponse.redirect(new URL(next, publicOrigin() ?? request.url));
  // The address of this page holds a code.
  response.headers.set("Referrer-Policy", "no-referrer");
  response.headers.set("Cache-Control", "no-store");
  return response;
}
