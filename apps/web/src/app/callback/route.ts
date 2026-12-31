import { handleAuth } from "@workos-inc/authkit-nextjs";
import { NextResponse } from "next/server";
import { publicOrigin } from "@/lib/server/origin";

export const GET = handleAuth({
  baseURL: publicOrigin(),
  onError: ({ error, request }) => {
    console.error("Sign-in failed:", error instanceof Error ? error.message : "unknown error");
    return NextResponse.redirect(new URL("/?sign_in=failed", publicOrigin() ?? request.url));
  },
});
