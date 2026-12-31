import { authkitMiddleware } from "@workos-inc/authkit-nextjs";

// Keeps the session fresh. It does not decide access: the pages choose a screen, and the
// API proxy and the API itself refuse callers who are not allowed.
export default authkitMiddleware();

export const config = { matcher: ["/", "/admin", "/github/callback", "/api/v1/:path*"] };
