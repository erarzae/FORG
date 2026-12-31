"""Puts FORG's public preview on its own Sprite. Run it from the repository's root.

    python3 deploy/preview/deploy.py check              # Reads local files only.
    python3 deploy/preview/deploy.py create --approve   # Creates the Sprite; costs money from here.
    python3 deploy/preview/deploy.py deploy             # Uploads, builds, and starts this code.
    python3 deploy/preview/deploy.py verify             # Tests it; its address is still private.
    python3 deploy/preview/deploy.py publish --approve  # Opens the address to everybody.
    python3 deploy/preview/deploy.py allow-execution --approve   # Then deploy again.
    python3 deploy/preview/deploy.py status | logs api|http|watch | unpublish

It works on one Sprite, by name, and has no command that deletes anything. It needs only
Python. Settings come from the repository's .env files and are never printed.
"""

import argparse
import io
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[2]
NAME = "forg-app-prod"
API = "https://api.sprites.dev/v1"
UPLOAD = "/home/sprite/.forg-upload"
SETUP = f"{UPLOAD}/setup.sh"
SPEND_LIMIT_CENTS = 4_000
CONFIG = {"auto_idle": False, "max_cpus": 2, "max_ram_gb": 4, "max_disk_gb": 20}

# The server gets a token of its own, which expires, may create a limited number of Sprites,
# and can be revoked alone. It is kept here because Sprites shows it once. Without it,
# execution is off. It is NOT limited to some Sprites: Sprites lets only such a token use names
# that a connector's access policy covers, and the agent needs its connectors. FORG itself
# refuses every name but those of its temporary Sprites (execution/sandbox/factory.py).
TASK_TOKEN = Path.home() / ".forg" / "preview-task-token.json"
TASK_TOKEN_DAYS = 14
TASK_TOKEN_SPRITES = 25  # All that it may ever create.

# Taken over as they are. The GitHub App is left out on purpose: see README.md.
API_SETTINGS = ("WORKOS_CLIENT_ID", "WORKOS_API_KEY", "FORG_ADMIN_GITHUB_IDS", "GEMINI_API_KEY")
API_OPTIONAL = (
    "GEMINI_MODEL", "PINECONE_ENABLED", "PINECONE_API_KEY", "PINECONE_INDEX_NAME",
    "PINECONE_CLOUD", "PINECONE_REGION",
)
WEB_SETTINGS = ("WORKOS_CLIENT_ID", "WORKOS_API_KEY")
LEFT_OUT = re.compile(
    r"(^|/)(\.env(\..*)?|\.git|node_modules|data|tests|\.next|\.venv|__pycache__)(/|$)"
    r"|\.(db|sqlite3?|pem|key|log|tsbuildinfo)$|\.db-|\.test\.tsx?$"
)


class Problem(Exception):
    pass


def settings(path: str) -> dict[str, str]:
    found = {}
    for line in (ROOT / path).read_text(encoding="utf-8").splitlines():
        if match := re.match(r"\s*([A-Z][A-Z0-9_]*)\s*=\s*(.*?)\s*$", line):
            value = match[2]
            if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            found[match[1]] = value
    return found


def token() -> str:
    value = os.environ.get("SPRITES_TOKEN") or settings(".env").get("SPRITES_TOKEN")
    if not value:
        raise Problem("SPRITES_TOKEN is not set.")
    return value


def task_token() -> str | None:
    if not TASK_TOKEN.is_file():
        return None
    kept = json.loads(TASK_TOKEN.read_text())
    if kept["expires_at"] < time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()):
        return None
    return kept["token"]


def send(
    method: str, path: str, body=None, *, content: bytes | None = None, seconds=60,
    credential: str | None = None,
):
    """Yield the answer line by line. Errors never include the token or what was sent."""
    headers = {
        "Authorization": f"Bearer {credential or token()}",
        "Sprites-Api-Version": "2026-12-01",
        "Content-Type": "application/json" if content is None else "application/octet-stream",
        "User-Agent": "FORG-Deploy",
    }
    data = content if content is not None else None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(f"{API}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=seconds) as answer:
            for line in answer:
                if line.strip():
                    yield json.loads(line)
    except urllib.error.HTTPError as error:
        raise Problem(f"Sprites answered {error.code}: {error.read(400).decode(errors='replace')}")
    except (urllib.error.URLError, TimeoutError) as error:
        raise Problem(f"Sprites could not be reached, so the outcome is unknown: {error}")


def one(method: str, path: str, body=None, **options) -> dict:
    lines = list(send(method, path, body, **options))
    for line in lines:
        if line.get("type") == "error":
            raise Problem(f"Sprites reported: {json.dumps(line)[:400]}")
    return lines[-1] if lines else {}


def sprite() -> dict:
    return one("GET", f"/sprites/{NAME}")


def origin() -> str:
    url = (sprite().get("url") or "").rstrip("/")
    if not re.fullmatch(r"https://[a-z0-9.-]+\.sprites\.app", url):
        raise Problem("The Sprite has no usable address.")
    return url


def upload(name: str, content: bytes) -> None:
    done = one(
        "PUT", f"/sprites/{NAME}/fs/write?path={UPLOAD}/{name}&mode=0600&mkdirParents=true",
        content=content, seconds=300,
    )
    if done.get("size") != len(content):
        raise Problem(f"{name} was not stored completely.")


def run(*argv: str, seconds: int = 600) -> None:
    """Run one command as root and show what it prints."""
    print("->", shlex.join(argv))
    status = None
    body = {"argv": list(argv), "user": "root", "timeout_ms": seconds * 1000}
    for event in send("POST", f"/sprites/{NAME}/exec", body, seconds=seconds + 30):
        if event.get("type") in ("stdout", "stderr"):
            sys.stdout.write(event.get("data", ""))
        elif event.get("type") == "exec":
            status = event.get("exit_status")
        elif event.get("type") == "error":
            raise Problem(f"Sprites reported: {json.dumps(event)[:400]}")
    if status != 0:
        raise Problem(f"The command ended with {status}.")


def source() -> bytes:
    """The files as they are now, committed or not, without tests, data, or settings."""
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--",
         "apps", "deploy/preview", "package.json", "package-lock.json", "README.md"],
        cwd=ROOT, check=True, capture_output=True,
    ).stdout.decode().split("\0")
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for path in sorted(set(filter(None, listed))):
            file = ROOT / path
            # FORG's synthetic repositories are the only tests that a trial needs.
            named = path.removeprefix("apps/api/tests/fixtures/repositories/")
            if LEFT_OUT.search(named) or not file.is_file() or file.is_symlink():
                continue
            entry = tarfile.TarInfo(path)
            entry.size, entry.mode = file.stat().st_size, 0o755 if path.endswith(".sh") else 0o644
            entry.mtime = int(file.stat().st_mtime)
            with file.open("rb") as content:
                archive.addfile(entry, content)
    packed = buffer.getvalue()
    # The last guard against a secret in a file that nobody expected to hold one.
    with tarfile.open(fileobj=io.BytesIO(packed)) as archive:
        contents = b"\0".join(archive.extractfile(item).read() for item in archive)
    for name, value in (settings(".env") | settings("apps/web/.env.local")).items():
        if re.search(r"KEY$|TOKEN$|SECRET$|PASSWORD$", name) and len(value) > 11:
            if value.encode() in contents:
                raise Problem(f"The files to upload contain the value of {name}.")
    if len(packed) > 16 * 1024 * 1024:
        raise Problem("The files are too large to upload.")
    return packed


def environment(address: str) -> dict[str, bytes]:
    """What each process gets, and nothing that it does not need."""
    backend, frontend = settings(".env"), settings("apps/web/.env.local")
    missing = [name for name in API_SETTINGS if not backend.get(name)]
    missing += [f"{name} (web)" for name in WEB_SETTINGS if not frontend.get(name)]
    if missing:
        raise Problem("Missing settings: " + ", ".join(missing))
    if backend["WORKOS_CLIENT_ID"] != frontend["WORKOS_CLIENT_ID"]:
        raise Problem("The API and the web app name different WorkOS applications.")
    api = {name: backend[name] for name in (*API_SETTINGS, *API_OPTIONAL) if backend.get(name)}
    api |= {
        "FORG_ENVIRONMENT": "production",
        "FORG_WEB_ORIGIN": address,
        "FORG_DATABASE_PATH": "/var/lib/forg/forg.db",
        "FORG_REPOSITORY_STORAGE_ROOT": "/var/lib/forg/snapshots",
        "FORG_SIGNUP_MODE": "public",
        "AI_PROVIDER": "gemini",
        "SPRITES_ENABLED": "false",
        "FORG_SANDBOX_ENABLED": "false",
        "FORG_AGENT_RUNTIME": "sprite",
        "FORG_CODING_ON_CONNECTED_REPOSITORIES": "false",
    }
    if (limited := task_token()) is not None:
        api |= {
            "SPRITES_ENABLED": "true", "FORG_SANDBOX_ENABLED": "true", "SPRITES_TOKEN": limited,
        }
    web = {name: frontend[name] for name in WEB_SETTINGS}
    web |= {
        "WORKOS_COOKIE_PASSWORD": secrets.token_urlsafe(36),  # Only for this deployment.
        "NEXT_PUBLIC_API_URL": "http://127.0.0.1:8000",
        "NEXT_PUBLIC_WORKOS_REDIRECT_URI": f"{address}/callback",
    }
    return {
        f"{part}.env": "".join(f"{k}={shlex.quote(v)}\n" for k, v in values.items()).encode()
        for part, values in (("api", api), ("web", web))
    }


def services() -> dict[str, dict]:
    def service(what: str, *command: str, **more) -> dict:
        # The supervisor runs as the user "sprite"; the scripts give up root themselves.
        return {
            "description": what,
            "process": {"argv": ["/usr/bin/sudo", "-n", *command], "cwd": "/"},
            "restart": "always",
            "stop_grace_ms": 20_000,
            "desired_state": "running",
            **more,
        }

    return {
        # Without an endpoint it has no address and no other Sprite can be let in.
        "api": service("FORG API, only for the web app in this Sprite.", "/opt/forg/bin/run.sh", "api"),
        # "http" is the service behind the Sprite's address.
        "http": service(
            "FORG web app.", "/opt/forg/bin/run.sh", "web",
            endpoint={"port": 8080, "protocol": "http"}, needs=["api"],
        ),
        "watch": service("Restarts parts of FORG that hang.", "/opt/forg/bin/watch.sh"),
    }


def fetch(address: str, path: str, *, signed: bool, follow: bool = False):
    class Stay(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *_):
            return None

    headers = {"User-Agent": "FORG-Deploy", "Accept": "text/html"}
    if signed:  # Sprites checks this and removes it before FORG sees the request.
        headers["Authorization"] = f"Bearer {token()}"
    opener = urllib.request.build_opener() if follow else urllib.request.build_opener(Stay)
    try:
        answer = opener.open(urllib.request.Request(address + path, headers=headers), timeout=90)
    except urllib.error.HTTPError as error:
        answer = error
    return answer.status, dict(answer.headers), answer.read(300_000).decode(errors="replace")


def check(_) -> None:
    packed = source()
    environment("https://example.sprites.app")
    with tarfile.open(fileobj=io.BytesIO(packed)) as archive:
        print(f"{len(archive.getnames())} files, {len(packed) / 1024:.0f} KiB. No secret in them.")
    print("All settings are there. Nothing was sent.")


def create(arguments) -> None:
    if not arguments.approve:
        raise Problem("This creates a billable Sprite. Add --approve.")
    body = {"name": NAME, "config": CONFIG, "url_settings": {"auth": "sprite"}}
    one("POST", "/sprites", body, seconds=600)  # Refused if the name exists.
    one("PUT", f"/sprites/{NAME}", {"spend_limit": {"amount_cents": SPEND_LIMIT_CENTS}})
    status(arguments)
    address = origin()
    print(f"""
Add these in the WorkOS dashboard under Redirects. Keep the ones for localhost.
  Redirect URI:  {address}/callback
  Sign-out URI:  {address}""")


def deploy(_) -> None:
    address, release = origin(), time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    packed, files = source(), environment(address)
    upload("source.tar.gz", packed)
    upload("setup.sh", (ROOT / "deploy/preview/setup.sh").read_bytes())
    run("/bin/bash", SETUP, "system")
    run("/bin/bash", SETUP, "packages", release)
    run("/bin/bash", SETUP, "web", release, address)
    for name, content in files.items():
        upload(name, content)
    run("/bin/bash", SETUP, "secrets")
    run("/bin/bash", SETUP, "activate", release)
    for name, definition in services().items():
        one("PUT", f"/sprites/{NAME}/services/{name}", definition)
        # A service that ran before still runs the earlier release.
        one("POST", f"/sprites/{NAME}/services/{name}/restart", {}, seconds=120)
    print(f"Release {release} is in place.")


def verify(_, *, public: bool | None = None) -> None:
    address = origin()
    is_public = (sprite().get("url_settings") or {}).get("auth") == "public"
    public = is_public if public is None else public
    results = []

    def expect(what: str, passed: bool) -> None:
        results.append(passed)
        print("pass " if passed else "FAIL ", what)

    for name in ("api", "http", "watch"):
        runtime = one("GET", f"/sprites/{NAME}/services/{name}")
        runtime = (runtime.get("data") or runtime).get("runtime") or {}
        expect(f"service {name} runs ({runtime.get('restart_count')} restarts)", runtime.get("running") is True)
    signed = not public
    code, _, page = fetch(address, "/", signed=signed)
    expect("the sign-in page loads", code == 200 and "Continue with GitHub" in page)
    code, headers, _ = fetch(address, "/sign-in", signed=signed)
    place = headers.get("Location") or headers.get("location") or ""
    expect("signing in goes to WorkOS and comes back here", code in (302, 303, 307) and place.startswith("https://")
           and urllib.request.quote(f"{address}/callback", safe="") in place)
    code, headers, _ = fetch(address, "/callback", signed=signed)
    place = headers.get("Location") or headers.get("location") or ""
    expect("a failed sign-in stays on this address", place.startswith(f"{address}/"))
    code, _, _ = fetch(address, "/api/v1/tasks", signed=signed)
    expect("the API refuses visitors without a session", code == 401)
    for path in ("/docs", "/openapi.json"):
        code, _, _ = fetch(address, path, signed=signed)
        expect(f"FastAPI's {path} is not reachable", code == 404)
    code, _, page = fetch(address, "/", signed=False)
    expect("strangers see the page" if public else "strangers do not see the page",
           (code == 200 and "Continue with GitHub" in page) is public)
    run("/bin/bash", "-c",
        "set -e; curl -fsS http://127.0.0.1:8000/healthz; echo; ps -o user:12,args -C uvicorn,node | cut -c1-90;"
        " ss -ltnH | awk '{print $4}' | sort -u; stat -c '%a %U %n' /etc/forg/*.env /var/lib/forg/forg.db;"
        " for file in /var/lib/forg/forg.db /etc/forg/api.env /etc/forg/web.env; do"
        " if setpriv --reuid=forg-web --regid=forg-web --init-groups head -c1 $file >/dev/null 2>&1;"
        " then echo \"The web app can read $file.\"; exit 1; else echo \"web app refused: $file\"; fi; done", seconds=60)
    grants = one("GET", f"/sprites/{NAME}/service-grants")
    # Grants whose target is this Sprite. Opening the address makes one of its own.
    inbound = (grants.get("data") or {}).get("target")
    expect("no other Sprite is let in", isinstance(inbound, list)
           and all(str(grant.get("id", "")).startswith("url-public-") for grant in inbound))
    if not all(results):
        raise Problem("Not everything passed.")
    print(address)


def publish(arguments) -> None:
    if not arguments.approve:
        raise Problem("This opens the preview to the internet. Add --approve.")
    verify(arguments, public=False)
    one("PUT", f"/sprites/{NAME}", {"url_settings": {"auth": "public"}})
    time.sleep(5)
    verify(arguments, public=True)


def allow_execution(arguments) -> None:
    if not arguments.approve:
        raise Problem("This lets the preview create billable Sprites. Add --approve.")
    if task_token() is not None:
        raise Problem(f"There is a valid token already in {TASK_TOKEN}.")
    made = one("POST", "/tokens", {
        "description": "FORG preview backend",
        "ttl": TASK_TOKEN_DAYS * 86_400,
        "max_sprites": TASK_TOKEN_SPRITES,
    })
    TASK_TOKEN.parent.mkdir(mode=0o700, exist_ok=True)
    with open(os.open(TASK_TOKEN, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as file:
        json.dump({name: made[name] for name in ("token", "id", "expires_at")}, file)
    print(f"Expires {made['expires_at']}. ID for revoking it: {made['id']}")


def unpublish(_) -> None:
    one("PUT", f"/sprites/{NAME}", {"url_settings": {"auth": "sprite"}})
    print("Only administrators of the organization can open it now.")


def status(_) -> None:
    found = sprite()
    shown = ("name", "status", "url", "url_settings", "spend_limit")
    print(json.dumps({name: found.get(name) for name in shown}, indent=2))


def logs(arguments) -> None:
    for line in send("GET", f"/sprites/{NAME}/services/{arguments.service}/logs"):
        if line.get("type") == "log":
            sys.stdout.write(line.get("data", "").rstrip("\n") + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(required=True, metavar="command")
    for action in (check, create, allow_execution, deploy, verify, publish, unpublish, status, logs):
        command = commands.add_parser(action.__name__.replace("_", "-"))
        command.set_defaults(action=action)
        if action in (create, allow_execution, publish):
            command.add_argument("--approve", action="store_true")
        if action is logs:
            command.add_argument("service", choices=("api", "http", "watch"))
    arguments = parser.parse_args()
    try:
        arguments.action(arguments)
    except Problem as problem:
        print(f"Stopped: {problem}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
