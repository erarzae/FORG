/**
 * The address of FORG as the browser sees it. Behind a proxy, `request.url` names the
 * address that Next.js listens on, so a redirect must not be built from it.
 */
export function publicOrigin(): string | undefined {
  const redirectUri = process.env.NEXT_PUBLIC_WORKOS_REDIRECT_URI;
  return redirectUri ? new URL(redirectUri).origin : undefined;
}
