import { withAuth } from "@workos-inc/authkit-nextjs";
import type { NextRequest } from "next/server";
import { forwardToApi } from "@/lib/server/forward";

async function forward(request: NextRequest): Promise<Response> {
  const { accessToken } = await withAuth();
  return forwardToApi(request, accessToken, process.env.NEXT_PUBLIC_API_URL);
}

export { forward as GET, forward as POST, forward as PUT, forward as DELETE };
