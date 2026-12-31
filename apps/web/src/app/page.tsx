import { withAuth } from "@workos-inc/authkit-nextjs";
import { signOutAction } from "@/app/actions";
import { AccessScreen } from "@/components/access-screen";
import { Dashboard } from "@/components/dashboard";
import { SignInScreen } from "@/components/sign-in-screen";
import { getAccess } from "@/lib/server/access";

export default async function Home({
  searchParams,
}: {
  searchParams: Promise<{ sign_in?: string }>;
}) {
  const { user, accessToken } = await withAuth();
  if (!user) return <SignInScreen failed={(await searchParams).sign_in === "failed"} />;
  const access = await getAccess(accessToken, process.env.NEXT_PUBLIC_API_URL);
  if (access.state !== "open") {
    return <AccessScreen access={access} email={user.email} signOut={signOutAction} />;
  }
  return <Dashboard email={user.email} isAdmin={access.isAdmin} signOut={signOutAction} />;
}
