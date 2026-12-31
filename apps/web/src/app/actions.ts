"use server";

import { signOut } from "@workos-inc/authkit-nextjs";
import { publicOrigin } from "@/lib/server/origin";

export async function signOutAction() {
  // Must be one of the sign-out addresses in WorkOS, which otherwise uses its default.
  await signOut({ returnTo: publicOrigin() });
}
