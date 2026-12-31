import { withAuth } from "@workos-inc/authkit-nextjs";
import { notFound, redirect } from "next/navigation";
import { signOutAction } from "@/app/actions";
import { AdminConsole } from "@/components/admin-console";
import { getAccess } from "@/lib/server/access";

export default async function AdminPage() {
  const { user, accessToken } = await withAuth();
  if (!user) redirect("/");
  const access = await getAccess(accessToken, process.env.NEXT_PUBLIC_API_URL);
  // The home page explains why the API is unavailable or the account is blocked.
  if (access.state !== "open") redirect("/");
  if (!access.isAdmin) notFound();
  return (
    <AdminConsole
      email={user.email}
      inviteOnly={access.inviteOnly}
      signOut={signOutAction}
    />
  );
}
