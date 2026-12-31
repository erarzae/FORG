# Public preview on a Sprite

Runs FORG on one always-on Sprite, `forg-app-prod`, at its `sprites.app` address. It uses SQLite on the Sprite's disk and is meant for a preview, not for production.

| Service | Listens on | Account | Reachable from |
| - | - | - | - |
| `http` (Next.js) | `0.0.0.0:8080` | `forg-web` | The Sprite's address |
| `api` (FastAPI) | `127.0.0.1:8000` | `forg-api` | Only inside this Sprite |
| `watch` | nothing | root | Restarts a part that does not answer three times in a row |

The browser talks only to Next.js, which adds the user's token and calls the API.

## Deploy

From the repository's root, with `SPRITES_TOKEN` in the environment or in `.env`:

```bash
python3 deploy/preview/deploy.py check
python3 deploy/preview/deploy.py create --approve    # Costs money from here on.
python3 deploy/preview/deploy.py deploy
python3 deploy/preview/deploy.py verify
python3 deploy/preview/deploy.py publish --approve   # Open to everybody.
```

`create` prints two addresses. Add them in WorkOS under **Redirects**, next to those for localhost, or nobody can sign in.

## Allow execution

```bash
python3 deploy/preview/deploy.py allow-execution --approve
python3 deploy/preview/deploy.py deploy
```

The first command asks Sprites for a token of its own for the preview, and `deploy` uploads that one. **The organization's `SPRITES_TOKEN` itself never leaves your computer.** The preview's token:

- may create 25 Sprites in all, and expires after 14 days
- can be revoked without touching any other token
- **can reach every Sprite of the organization.** Whoever takes over the server could use it for that. Sprites refuses a narrower one, because the connectors trust the names of FORG's temporary Sprites. FORG itself refuses to touch any Sprite without a name that it generated, `forg-task-` and 32 characters
- is kept in `~/.forg/preview-task-token.json`, with the ID that revokes it: `DELETE /v1/tokens/<id>`

When it is used up or expired, remove that file and repeat both commands. Without the file, `deploy` turns execution off.

`FORG_CODING_ON_CONNECTED_REPOSITORIES` stays `false`. So the dashboard can run a connectivity check, by an administrator, but no code changes on repositories that people add. The whole workflow runs only on [FORG's synthetic repositories](../../docs/coding-execution.md#synthetic-repositories), from inside the Sprite and with a database of its own:

```bash
sudo /opt/forg/bin/run.sh tool -m forg_api.execution.trial prepare node-service --task "Add ..."
```

## New versions

Run `deploy` again for a new version. It ends running requests and everybody's session, and keeps the database. `unpublish` closes the address at once.

## Settings

The script reads `.env` and `apps/web/.env.local`, uploads each process only what it needs as a file, and never prints a value. In the Sprite, the files are in `/etc/forg`, readable only by root.

- **API:** `WORKOS_CLIENT_ID`, `WORKOS_API_KEY`, `FORG_ADMIN_GITHUB_IDS`, `GEMINI_API_KEY`, if set `GEMINI_MODEL` and `PINECONE_*`, and the preview's own `SPRITES_TOKEN` if execution is allowed
- **Web app:** `WORKOS_CLIENT_ID`, `WORKOS_API_KEY`, and a new `WORKOS_COOKIE_PASSWORD`

## Left out on purpose

- **Changing repositories that people add.** See [Allow execution](#allow-execution).
- **The GitHub App.** Private repositories cannot be connected. Public ones by address and ZIP files work.
- **Existing data.** The database starts empty.

## Limitations

1. There is one machine and no backup of the database.
2. A restart ends plans that are being made. Such a task has to be cancelled and created again.
3. Anybody with a GitHub account can sign up and use the Gemini key, within FORG's limits for each person.
4. The Sprite's name starts with `forg-`, so the connectors for task Sprites accept it too. FORG does not use them from here.
5. The Sprite stops if it reaches its spend limit of $40 in a month.
