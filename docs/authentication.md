# Authentication

People sign in to FORG with WorkOS AuthKit. Signing in with GitHub through WorkOS only identifies the person; it does not give FORG access to their repositories.

## How it works

1. The web app sends the visitor to AuthKit. AuthKit returns them to `/callback`, and the web app stores the session in an encrypted cookie that scripts cannot read.
2. The browser sends every API request to the web app, which adds the access token on the server and passes the request to the API. The token never reaches scripts in the page.
3. The API checks the token and takes the user from its `sub` claim. It never uses a user ID sent by the browser.

The API accepts a token only if:

- It has a valid RS256 signature from one of the environment's current WorkOS keys.
- It has not expired. A clock difference of up to 30 seconds is allowed.
- Its issuer matches the one in WorkOS's discovery document.
- It was issued to FORG's application.
- It belongs to a person's session, not to an agent or widget.

Every route under `/api/v1` needs a valid token, including routes added later. On someone's first request, the API also asks WorkOS for their GitHub identity, and stores its numeric ID and their email address with the account. By default, that registers the person: see [Accounts](accounts.md).

## Configuration

`apps/web/.env.local`:

| Variable | Secret | Purpose |
| - | - | - |
| `WORKOS_CLIENT_ID` | No | Identifies FORG's application |
| `WORKOS_API_KEY` | **Yes** | Lets the web server call WorkOS |
| `WORKOS_COOKIE_PASSWORD` | **Yes** | Encrypts the session cookie; at least 32 characters |
| `NEXT_PUBLIC_WORKOS_REDIRECT_URI` | No | `http://localhost:3000/callback` |

`.env` in the project root:

| Variable | Secret | Purpose |
| - | - | - |
| `WORKOS_CLIENT_ID` | No | The application that tokens must belong to; the same value as above |
| `WORKOS_API_KEY` | **Yes** | Lets the API read verified GitHub identities and end the sessions of suspended accounts; the same value as above |
| `FORG_ADMIN_GITHUB_IDS` | No | Numeric GitHub user IDs of the administrators, separated by commas |
| `FORG_SIGNUP_MODE` | No | `public` (default) or `invite_only` |

Without the client ID, the API refuses every request with HTTP 503. Without the API key, it refuses people whose GitHub identity it has not checked yet. Restart it after changing `.env`.

In the WorkOS dashboard, keep GitHub as the only enabled sign-in method, and allow sign-up so that new people can register.

In the WorkOS dashboard, under the application's **Redirects** tab, set:

- **Redirect URI:** `http://localhost:3000/callback`
- **Sign-out URI:** `http://localhost:3000`
- **Initiate login URI:** `http://localhost:3000/sign-in`

Open the dashboard at `http://localhost:3000`, not `127.0.0.1`: the cookie belongs to the address that AuthKit returns to.

## Limitations

1. **A sign-out does not cancel a token that was already issued.** The API accepts it until it expires. A suspension does take effect at once.
2. **The web app passes on at most 10 MB per request**, the Next.js limit when middleware is used. Larger ZIP uploads must go straight to the API with a token.
3. **`/docs` and `/openapi.json` are open.** They describe the API but give no access to data.
