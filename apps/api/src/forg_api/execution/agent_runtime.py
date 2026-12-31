"""FORG's coding agent. This file runs inside a Sprite, not in the backend.

The backend never imports it. It uploads it unchanged, together with a job, and starts it
as root from a directory that only root can enter. It needs only Python's standard library.

The agent holds no key. It asks ``sprite-env`` for connectors and calls the model, and
GitHub for public reference material, through the Sprite's connector gateway, which adds
the credentials outside the Sprite.

The model can only choose among the functions below. It never gets a shell: it reads files
of the transferred snapshot, edits approved files in memory, and starts the approved checks
as they were approved, isolated, without network, and unprivileged. What it returns is a
proposal that the backend validates, writes, and checks again by itself.
"""

import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

GATEWAY = "http://sprite.internal/v1/gateway"
MAX_ANSWER_BYTES = 8 * 1024 * 1024
MAX_FILE_BYTES = 256 * 1024
MAX_WRITTEN_CHARACTERS = 512 * 1024
MAX_READ_CHARACTERS = 60_000
MAX_CONVERSATION_CHARACTERS = 1_500_000
MAX_MODEL_CALLS = 40
# For one answer: the first request and its repetitions.
MAX_REQUESTS = 6
MAX_GITHUB_CALLS = 5
MAX_STEPS = 100
MAX_LISTED = 1_000
MAX_MATCHES = 60
KEPT_OUTPUT_CHARACTERS = 8_000
MAX_CASES = 60
MAX_DROPPED = 20
# How often checks are held back because cases are missing. Then they run anyway, and the
# backend reports what is untested.
MAX_CASE_REMINDERS = 2
CASE_KINDS = ("valid", "malformed", "boundary", "wrong_type", "other")
MODEL_TIMEOUT_SECONDS = 150
# Kept free at the end, to stop a check and to print the report.
RESERVED_SECONDS = 15
_MATCHES = ("connected", "restricted", "available", "none")


class Stopped(Exception):
    """The agent cannot go on. ``code`` is one of FORG's own words."""

    def __init__(self, code, wait=None):
        super().__init__(code)
        self.code = code
        self.wait = wait  # Seconds, if whoever refused said when to come back.


class Refused(Exception):
    """A function call that the model may correct."""


# --- Connectors -----------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *arguments):
        return None  # Nothing may be sent anywhere but to the gateway.


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def find_connector(query, provider):
    """Ask Sprites for a connector. Return its state and, if it is usable, its address."""
    program = shutil.which("sprite-env") or shutil.which(
        "sprite-env", path="/.sprite/bin:/usr/local/bin:/usr/bin"
    )
    if program is None:
        return "unsupported", None
    try:
        done = subprocess.run(
            [program, "connectors", "find", query],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=30,
        )
        answer = json.loads(done.stdout)
        match = answer.get("match")
        if match != "connected":
            return (match if match in _MATCHES else "unreadable"), None
        base = str(answer["connector"]["gateway_base_url"]).rstrip("/")
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
        return "unreadable", None
    # The address must be a connector of this Sprite's own gateway, and nothing else.
    address = re.fullmatch(re.escape(GATEWAY) + r"/([A-Za-z0-9_-]+)/[A-Za-z0-9_-]+", base)
    if address is None:
        return "unreadable", None
    if address[1] != provider:
        return "unexpected_provider", None  # The search is by text, so it can find another kind.
    return "connected", base


def read_limit(error):
    """What a 429 means: Google calls a limit per minute and a used-up quota the same."""
    try:
        text = error.read(100_000).decode("utf-8", "replace")
    except (OSError, ValueError, http.client.HTTPException):
        text = ""
    lower = text.lower()
    if (
        "perday" in lower
        or "per day" in lower
        or re.search(r'"quotavalue": *"0"|limit: 0\b', lower)
        or re.search(r"credits? (is |are |have been )?(depleted|exhausted)", lower)
    ):
        return Stopped("model_quota_exhausted")
    found = re.search(r'"retrydelay": *"(\d+(?:\.\d+)?)s"|retry in (\d+(?:\.\d+)?)s', lower)
    seconds = found and (found[1] or found[2])
    if not seconds and re.fullmatch(r"\d{1,5}", error.headers.get("Retry-After") or ""):
        seconds = error.headers["Retry-After"]
    return Stopped("connector_rate_limited", float(seconds) if seconds else None)


def call(url, body=None, accept="application/json", timeout=30):
    """One gateway request. It never carries a credential: the gateway adds it."""
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8", "replace")
    headers = {"Accept": accept, "User-Agent": "sprite-agent"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers)
    try:
        with _OPENER.open(request, timeout=max(1, timeout)) as response:
            content = response.read(MAX_ANSWER_BYTES + 1)
    except urllib.error.HTTPError as error:
        limit = read_limit(error) if error.code == 429 else None
        error.close()
        if error.code in (401, 403):
            raise Stopped("connector_denied") from None
        if limit is not None:
            raise limit from None
        raise Stopped("connector_unavailable" if error.code >= 500 else "connector_refused") from None
    except (OSError, ValueError, http.client.HTTPException):
        # Includes a name that does not resolve, a refused connection, and a timeout.
        raise Stopped("connector_unreachable") from None
    if len(content) > MAX_ANSWER_BYTES:
        raise Stopped("connector_refused")
    return content


def call_json(url, body=None, timeout=30):
    try:
        answer = json.loads(call(url, body, timeout=timeout))
    except ValueError:
        raise Stopped("connector_refused") from None
    if not isinstance(answer, dict):
        raise Stopped("connector_refused")
    return answer


class Gemini:
    """The generateContent API, reached through a Custom API connector."""

    def __init__(self, base, model, instructions, functions, thinking=""):
        self.address = f"{base}/v1beta/models/{model}"
        self.name = f"models/{model}"
        self.instructions = instructions
        self.functions = functions
        self.thinking = {"thinkingConfig": {"thinkingLevel": thinking}} if thinking else {}
        self.calls = 0
        self.tokens = 0

    def confirm(self):
        """Before any code is sent, check that the connector really leads to the model."""
        if call_json(self.address).get("name") != self.name:
            raise Stopped("model_unavailable")

    def ask(self, contents, remaining):
        body = {
            "systemInstruction": {"parts": [{"text": self.instructions}]},
            "contents": contents,
            "tools": [{"functionDeclarations": self.functions}],
            "toolConfig": {"functionCallingConfig": {"mode": "ANY"}},
            "generationConfig": {"maxOutputTokens": 32_000, **self.thinking},
        }
        for attempt in range(MAX_REQUESTS):
            self.calls += 1
            try:
                answer = call_json(
                    f"{self.address}:generateContent", body,
                    timeout=min(MODEL_TIMEOUT_SECONDS, remaining()),
                )
                break
            except Stopped as stop:
                pause = min(4 * 3**attempt, 30)  # A busy model often stays so for a minute or two.
                limited = stop.code == "connector_rate_limited"
                if limited:
                    # Limits count per minute. Without a hint, wait one out.
                    pause = 20 + 20 * attempt if stop.wait is None else stop.wait + 1
                # The connector was confirmed before, so one lost connection may be chance.
                lost = stop.code == "connector_unreachable" and attempt == 0
                if (
                    attempt == MAX_REQUESTS - 1
                    or limited and attempt == 2
                    or not lost
                    and stop.code not in ("connector_rate_limited", "connector_unavailable")
                    or remaining() < pause + 30
                ):
                    raise
                time.sleep(pause)
        usage = answer.get("usageMetadata")
        used = usage.get("totalTokenCount") if isinstance(usage, dict) else None
        self.tokens += used if type(used) is int and used > 0 else 0
        try:
            content = answer["candidates"][0]["content"]
            parts = content["parts"]
            calls = [part["functionCall"] for part in parts if "functionCall" in part]
            if any(not isinstance(item["name"], str) for item in calls):
                return None, []
        except (KeyError, IndexError, TypeError):
            return None, []
        # Returned as it came: it holds signatures that the next request must repeat.
        return {**content, "role": "model"}, calls

    @staticmethod
    def results(answers):
        parts = []
        for request, answer in answers:
            response = {"name": request["name"], "response": answer}
            if request.get("id"):
                response["id"] = request["id"]
            parts.append({"functionResponse": response})
        return {"role": "user", "parts": parts}


class GitHub:
    """Reads a few public repositories that the job names, and nothing else.

    The connector's credential belongs to the operator and could reach their private
    repositories, so its address is never given to the model, and a repository that GitHub
    does not report as public is refused.
    """

    def __init__(self, base, repositories):
        self.base = base
        self.calls = 0
        self.repositories = []
        for name in repositories:
            answer = call_json(f"{base}/repos/{name}")
            if answer.get("private") is False and str(answer.get("full_name")).lower() == name.lower():
                self.repositories.append(name)
        if not self.repositories:
            raise Stopped("connector_refused")

    def read(self, repository, path, find):
        if repository not in self.repositories:
            raise Refused("This repository is not available.")
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*(/[A-Za-z0-9_][A-Za-z0-9_.-]*)*", path):
            raise Refused("Give a plain path inside the repository.")
        if self.calls >= MAX_GITHUB_CALLS:
            raise Refused("No more GitHub requests are allowed.")
        self.calls += 1
        try:
            content = call(
                f"{self.base}/repos/{repository}/contents/{path}",
                accept="application/vnd.github.raw+json",
            )
        except Stopped as stop:
            raise Refused(f"GitHub did not return this file ({stop.code}).") from None
        text = content.decode("utf-8", "replace")
        start = max(0, text.find(find) - 1_000) if find else 0
        return {"content": text[start : start + 8_000], "total_characters": len(text)}


# --- The repository -------------------------------------------------------------------


def uses_crlf(text):
    return "\r\n" in text and "\n" not in text.replace("\r\n", "")


class Repository:
    """The verified snapshot, which stays as it is, and the edits, kept in memory.

    Files are only read from root's copy. Code from the repository could replace files of
    the workspace with links, so the agent never reads those.
    """

    def __init__(self, paths, permitted, allow_deletion):
        self.source = paths["source"]
        self.workspace = paths["workspace"]
        self.home = paths["home"]
        self.owner = paths["owner"]
        self.permitted = set(permitted)
        self.allow_deletion = allow_deletion
        self.edits = {}
        self.original = set()
        for folder, _, names in os.walk(self.source):
            for name in names:
                self.original.add(os.path.relpath(os.path.join(folder, name), self.source))

    def exists(self, path):
        return self.edits[path] is not None if path in self.edits else path in self.original

    def paths(self):
        return sorted(path for path in self.original | set(self.edits) if self.exists(path))

    def _stored(self, path):
        with open(os.path.join(self.source, path), "rb") as file:
            content = file.read(MAX_FILE_BYTES + 1)
        if len(content) > MAX_FILE_BYTES or b"\0" in content:
            return None
        try:
            return content.decode("utf-8")
        except UnicodeDecodeError:
            return None

    def read(self, path):
        if not self.exists(path):
            raise Refused("This file does not exist.")
        if path in self.edits:
            return self.edits[path]
        text = self._stored(path)
        if text is None:
            raise Refused("This file is too large or is not text.")
        return text.replace("\r\n", "\n") if uses_crlf(text) else text

    def write(self, path, text):
        if path not in self.permitted:
            raise Refused("This file is not in permitted_files.")
        if text is None:
            if not self.allow_deletion:
                raise Refused("Deleting files is not approved.")
            if not self.exists(path):
                raise Refused("This file does not exist.")
        else:
            if "\0" in text or len(text.encode("utf-8", "replace")) > MAX_FILE_BYTES:
                raise Refused("The content is too large or is not text.")
            if path in self.original:
                self.read(path)  # A file that cannot be shown cannot be replaced either.
        changed = dict(self.edits)
        changed[path] = text
        if text is None and path not in self.original:
            del changed[path]
        if sum(len(item or "") for item in changed.values()) > MAX_WRITTEN_CHARACTERS:
            raise Refused("The changes are too large.")
        self.edits = changed

    def materialize(self):
        """Give the checks a fresh copy, whatever an earlier check did to the last one."""
        copy = os.path.join(os.getcwd(), "copy")
        shutil.rmtree(copy, ignore_errors=True)
        _tool("cp", "-a", "-T", self.source, copy)
        for path, text in self.edits.items():
            target = os.path.join(copy, path)
            if text is None:
                os.unlink(target)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if path in self.original and uses_crlf(self._stored(path) or ""):
                text = text.replace("\r\n", "\n").replace("\n", "\r\n")
            with open(target, "wb") as file:
                file.write(text.encode("utf-8", "replace"))
        _tool("rm", "-rf", self.workspace, self.home)
        os.mkdir(self.home, 0o700)
        _tool("chown", "-R", self.owner, copy, self.home)
        _tool("mv", "-T", copy, self.workspace)


def _tool(name, *arguments):
    done = subprocess.run(
        [f"/usr/bin/{name}", *arguments], stdin=subprocess.DEVNULL, capture_output=True
    )
    if done.returncode != 0:
        raise Stopped("workspace_failed")


# --- The approved checks --------------------------------------------------------------


class _Tail(threading.Thread):
    """Reads a stream to its end and keeps only the last part."""

    def __init__(self, stream):
        super().__init__(daemon=True)
        self.stream = stream
        self.kept = b""
        self.start()

    def run(self):
        try:
            while True:
                part = self.stream.read1(65_536)
                if not part:
                    break
                self.kept = (self.kept + part)[-4 * KEPT_OUTPUT_CHARACTERS :]
        except (OSError, ValueError):
            pass

    def text(self):
        text = self.kept.decode("utf-8", "replace")
        text = "".join(c for c in text if c in "\n\t" or c.isprintable())
        return text[-KEPT_OUTPUT_CHARACTERS:]


def run_check(check, repository, remaining):
    """Run one check exactly as it was approved. ``isolation`` takes every right away."""
    argv = list(check["argv"])
    if check["code_paths"]:
        # An approved file may be deleted or never created. Then there is nothing to parse.
        gone = {path for path in check["code_paths"] if not repository.exists(path)}
        argv = [item for item in argv if item not in gone]
        if gone == set(check["code_paths"]):
            return None
    timeout = min(check["timeout_seconds"], remaining() - RESERVED_SECONDS)
    if timeout < 1:
        raise Stopped("out_of_time")
    try:
        process = subprocess.Popen(
            [*check["isolation"], *argv], cwd=check["working_directory"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError:
        raise Stopped("workspace_failed") from None
    streams = _Tail(process.stdout), _Tail(process.stderr)
    timed_out = False
    try:
        process.wait(timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        # Every process of the check ends with the namespace that this one holds.
        process.kill()
        process.wait()
    for stream in streams:
        stream.join(5)
    return {
        "check": check["name"],
        "passed": process.returncode == 0 and not timed_out,
        "exit_code": process.returncode,
        "timed_out": timed_out,
        "stdout": streams[0].text(),
        "stderr": streams[1].text(),
    }


_TELLING = re.compile(
    r"not ok|\u2716|\u2717|assert|error|exception|panic|fail|expected|actual|received|traceback",
    re.IGNORECASE,
)


def failing_lines(result):
    """The lines of a failed check that say why, so that they are not lost in its output."""
    found = []
    for line in (result["stdout"] + "\n" + result["stderr"]).split("\n"):
        line = line.strip()[:300]
        if line and _TELLING.search(line) and line not in found:
            found.append(line)
    return found[:40]


_EXPECTATION = re.compile(
    r"assert|expect|should|raises|throws|refute"
    r"|[\"'`].*\b([Tt]rue|[Ff]alse|null|None|nil|\d+)\b", re.IGNORECASE,
)
_COMMENT = ("//", "#", "/*", "*", "--", "<!--")


def expectations(text):
    """The lines of a test file that say what must happen, without those commented out."""
    lines = (line.strip() for line in (text or "").split("\n"))
    return {
        line[:300] for line in lines
        if not line.startswith(_COMMENT) and _EXPECTATION.search(line)
    }


# Shown once, when the tests exist and before anything runs. It asks for what a model skips
# when its own tests already look complete, and holds for any kind of input.
REVIEW = (
    "Not run yet, and this used no check run. First review the code once, because your tests "
    "only show what you thought of. If it takes input, take one valid input of each kind and "
    "change one thing at a time: leave out each part; repeat each part and each separator; "
    "put each separator first and last in each part; insert a space, a line break, and an "
    "unusual character; make each part exactly as long or large as its limit and one more; "
    "pass a wrong type and nothing at all. Go through the code line by line for each, and "
    "write down what it returns and what it should return. Also make sure that ordinary "
    "valid input is not refused. Correct what is wrong, and add a separate, named test for "
    "each result that no test shows yet, so that one run shows every failure and not only "
    "the first. Then record the new cases and call run_checks again."
)


# --- The agent ------------------------------------------------------------------------


def _function(name, description, **parameters):
    required = [key for key, (_, needed) in parameters.items() if needed]
    schema = {
        "type": "object",
        "properties": {
            key: {"type": "string", "description": text} for key, (text, _) in parameters.items()
        },
    }
    if required:
        schema["required"] = required
    return {"name": name, "description": description, "parametersJsonSchema": schema}


def functions(allow_deletion, github):
    path = ("Path relative to the repository's root.", True)
    known = [
        _function("list_files", "List the repository's files.",
                  prefix=("Only paths that start with this.", False)),
        _function("read_file", "Read a text file as it is now, with your edits.", path=path,
                  start_line=("First line to return, from 1.", False)),
        _function("search", "Find a literal text in all files.", text=("What to find.", True)),
        _function("edit_file", "Replace a text that occurs exactly once in a permitted file.",
                  path=path, find=("Exact current text.", True), replace=("New text.", True)),
        _function("write_file", "Create a permitted file, or replace all of it.",
                  path=path, content=("The whole file.", True)),
        {
            "name": "record_cases",
            "description": "Say which behavior is needed and which test shows it. Replaces "
            "the cases recorded before. Do this before run_checks.",
            "parametersJsonSchema": {
                "type": "object",
                "properties": {"cases": {"type": "array", "items": {
                    "type": "object",
                    "properties": {
                        "requirement": {"type": "integer", "description":
                            "Number of the requirement in the first message, or 0 for a case "
                            "that follows from none of them."},
                        "kind": {"type": "string", "enum": list(CASE_KINDS)},
                        "case": {"type": "string", "description":
                            "The input or situation, and what must happen."},
                        "path": {"type": "string", "description": "The test file."},
                        "test": {"type": "string", "description":
                            "One line of that file, copied exactly, that tests this case. "
                            "Empty if nothing tests it: then say in case why not."},
                    },
                    "required": ["requirement", "kind", "case", "path", "test"],
                }}},
                "required": ["cases"],
            },
        },
        _function("run_checks", "Run every approved check on the current files."),
        _function("finish", "End the work once the checks pass.",
                  summary=("What you changed, in at most three sentences.", True)),
    ]
    if allow_deletion:
        known.append(_function("delete_file", "Delete a permitted file.", path=path))
    if github:
        known.append(_function(
            "github_reference",
            "Read a file of a public repository on GitHub, for reference only. Available: "
            + ", ".join(github.repositories),
            repository=("One of the available repositories.", True),
            path=("Path of the file in it.", True),
            find=("Return the part around this text.", False),
        ))
    return known


class Agent:
    def __init__(self, job):
        self.job = job
        self.deadline = time.monotonic() + job["seconds"]
        self.repository = Repository(job["paths"], job["permitted_files"], job["allow_deletion"])
        self.github = None
        self.connectors = []
        self.steps = []
        self.model = None
        self.rounds = 0
        self.passed = False
        self.done = False
        self.checked = None  # The edits of the last check run.
        self.accepted = None  # The edits of the last check run that passed.
        # Every version that failed, here or in the backend. None of them is checked again.
        self.failed = [dict(changes) for changes in job["failed"]]
        if self.failed:
            # The work goes on from the last one.
            self.repository.edits = dict(self.failed[-1])
        self.cases = list(job["cases"])
        self.reminders = 0
        self.reviewed = bool(self.failed)
        self.expected = {}  # What the tests of every version so far expected, by path.
        self.warned = set()
        for changes in self.failed:
            self._remember(changes)
        self.summary = ""

    def remaining(self):
        return self.deadline - time.monotonic()

    def run(self):
        try:
            self.connect()
            self.work()
            stop = "finished"
        except Stopped as error:
            stop = error.code
        edits = self.accepted if self.accepted is not None else self.checked
        return {
            "stop": stop,
            "summary": self.summary[:4_000],
            "changes": edits or {},
            "rounds": self.rounds,
            "checks_passed": self.accepted is not None,
            "later_version_failed": self.accepted is not None and self.accepted != self.checked,
            "cases": self.cases,
            "dropped_tests": sorted(line for _, line in self._dropped(edits or {}))[:MAX_DROPPED],
            "model_calls": self.model.calls if self.model else 0,
            "model_tokens": self.model.tokens if self.model else 0,
            "github_calls": self.github.calls if self.github else 0,
            "connectors": self.connectors,
            "steps": self.steps,
        }

    def _connect(self, service, query, provider):
        state, base = find_connector(query, provider)
        entry = {"service": service, "state": state}
        self.connectors.append(entry)
        return entry, base

    def connect(self):
        """Find the connectors. Without GitHub the work goes on; without a model it cannot."""
        if self.job["github"]:
            entry, base = self._connect("github", "github", "github")
            if base:
                try:
                    self.github = GitHub(base, self.job["github"])
                    entry["state"] = "ready"
                except Stopped as stop:
                    entry["state"] = stop.code
        model = self.job["model"]
        entry, base = self._connect("model", model["query"], model["provider"])
        if not base:
            raise Stopped("model_connector_missing")
        self.model = Gemini(
            base, model["name"], self.job["instructions"],
            functions(self.job["allow_deletion"], self.github), model["thinking"],
        )
        try:
            self.model.confirm()
        except Stopped as stop:
            entry["state"] = stop.code
            raise
        entry["state"] = "ready"

    def work(self):
        request = self.job["request"]
        for check in request.get("previous_attempt", {}).get("failed_checks", []):
            check["failing_lines"] = failing_lines(check)
        contents = [{"role": "user", "parts": [{"text": json.dumps(request, ensure_ascii=False)}]}]
        size, unusable = len(json.dumps(contents)), 0
        for _ in range(MAX_MODEL_CALLS):
            if self.remaining() < 2 * RESERVED_SECONDS:
                raise Stopped("out_of_time")
            message, requests = self.model.ask(contents, lambda: self.remaining() - RESERVED_SECONDS)
            if not requests:
                unusable += 1
                if unusable == 3:
                    raise Stopped("model_unusable")
                continue
            unusable = 0
            answers = []
            for request in requests:
                answers.append((request, self.answer(request)))
                if self.done:
                    return
            contents += [message, Gemini.results(answers)]
            size += len(json.dumps(contents[-2:]))
            if size > MAX_CONVERSATION_CHARACTERS:
                raise Stopped("too_many_steps")
        raise Stopped("too_many_steps")

    def answer(self, request):
        name, arguments = request["name"], request.get("args")
        arguments = arguments if isinstance(arguments, dict) else {}
        action = {
            "list_files": self.list_files,
            "read_file": self.read_file,
            "search": self.search,
            "edit_file": self.edit_file,
            "write_file": self.write_file,
            "delete_file": self.delete_file,
            "record_cases": self.record_cases,
            "run_checks": self.run_checks,
            "github_reference": self.github_reference,
            "finish": self.finish,
        }.get(name)
        step = {"action": name if action else "unknown", "path": None, "ok": True}
        path = arguments.get("path")
        if name != "github_reference" and isinstance(path, str):
            known = path in self.repository.permitted or path in self.repository.original
            step["path"] = path if known else None
        if len(self.steps) < MAX_STEPS:
            self.steps.append(step)
        try:
            if action is None:
                raise Refused("There is no such function.")
            return action(arguments)
        except Refused as error:
            step["ok"] = False
            return {"error": str(error)}

    @staticmethod
    def _text(arguments, name, default=None):
        value = arguments.get(name, default)
        if not isinstance(value, str):
            raise Refused(f"{name} is missing.")
        return value

    # What the model can call.

    def list_files(self, arguments):
        prefix = self._text(arguments, "prefix", "")
        found = [path for path in self.repository.paths() if path.startswith(prefix)]
        return {"files": found[:MAX_LISTED], "total": len(found)}

    def read_file(self, arguments):
        lines = self.repository.read(self._text(arguments, "path")).split("\n")
        try:
            start = max(1, int(arguments.get("start_line") or 1))
        except (TypeError, ValueError):
            start = 1
        text = "\n".join(lines[start - 1 :])
        return {
            "content": text[:MAX_READ_CHARACTERS],
            "total_lines": len(lines),
            "cut_off": len(text) > MAX_READ_CHARACTERS,
        }

    def search(self, arguments):
        wanted, found = self._text(arguments, "text"), []
        if not wanted:
            raise Refused("text is empty.")
        for path in self.repository.paths():
            try:
                lines = self.repository.read(path).split("\n")
            except Refused:
                continue
            for number, line in enumerate(lines, start=1):
                if wanted in line:
                    found.append(f"{path}:{number}: {line[:200]}")
                    if len(found) == MAX_MATCHES:
                        return {"matches": found, "cut_off": True}
        return {"matches": found, "cut_off": False}

    def _write(self, path, text):
        if self.rounds >= self.job["rounds"]:
            raise Refused("No check run is left, so nothing can be changed any more.")
        if text is not None and self.repository.exists(path) and self.repository.read(path) == text:
            raise Refused("This changes nothing: the file is already like that.")
        self.repository.write(path, text)
        return {"ok": True}

    def edit_file(self, arguments):
        path, find = self._text(arguments, "path"), self._text(arguments, "find")
        text = self.repository.read(path)
        count = text.count(find) if find else 0
        if count != 1:
            raise Refused(f"The text to find occurs {count} times, not once.")
        return self._write(path, text.replace(find, self._text(arguments, "replace")))

    def write_file(self, arguments):
        return self._write(self._text(arguments, "path"), self._text(arguments, "content"))

    def delete_file(self, arguments):
        return self._write(self._text(arguments, "path"), None)

    def github_reference(self, arguments):
        if self.github is None:
            raise Refused("There is no such function.")
        return self.github.read(
            self._text(arguments, "repository"), self._text(arguments, "path"),
            self._text(arguments, "find", ""),
        )

    def record_cases(self, arguments):
        given = arguments.get("cases")
        if not isinstance(given, list) or not given or len(given) > MAX_CASES:
            raise Refused(f"cases must be a list of 1 to {MAX_CASES} cases.")
        cases = []
        for item in given:
            item = item if isinstance(item, dict) else {}
            number = item.get("requirement")
            number = int(number) if type(number) in (int, float) and number == number // 1 else -1
            if not 0 <= number <= len(self.job["request"]["requirements"]):
                raise Refused("requirement must be the number of a requirement, or 0.")
            if item.get("kind") not in CASE_KINDS:
                raise Refused("kind must be one of: " + ", ".join(CASE_KINDS))
            text = {key: self._text(item, key, "").strip() for key in ("case", "path", "test")}
            if not text["case"]:
                raise Refused("case is missing.")
            cases.append({
                "requirement": number, "kind": item["kind"], "case": text["case"][:300],
                "path": text["path"][:300], "test": text["test"][:500],
            })
        self.cases = cases
        return {"ok": True, "still_missing": self.gaps()}

    def _remember(self, edits):
        for path, text in edits.items():
            if re.search(self.job["test_file"], path):
                known = self.expected.setdefault(path, set())
                known |= expectations(text)
                if path in self.repository.original:
                    known |= expectations(self.repository._stored(path))

    def _dropped(self, edits):
        """Expectations of earlier versions, or of the repository, that a version lacks."""
        kept = set().union(*(expectations(text) for text in edits.values()), set())
        return {
            (path, line) for path, lines in self.expected.items() if path in edits
            for line in lines if line not in kept
        }

    def gaps(self):
        """What the recorded cases leave open. Only what the files really hold counts."""
        if not self.cases:
            return ["No case is recorded. Call record_cases first."]
        found = []
        for case in self.cases:
            if not case["test"]:
                continue  # Openly untested, which the owner is told.
            try:
                known = re.search(self.job["test_file"], case["path"]) is not None
                known = known and case["test"] in self.repository.read(case["path"])
            except Refused:
                known = False
            if not known:
                found.append(f"This line is not in a test file {case['path']!r}: {case['test'][:200]}")
        covered = {case["requirement"] for case in self.cases}
        for number, text in enumerate(self.job["request"]["requirements"], start=1):
            if number not in covered:
                found.append(f"Requirement {number} has no case: {text[:300]}")
        if all(case["kind"] in ("valid", "other") for case in self.cases):
            found.append(
                "No case is malformed input, a boundary, or a wrong type. Add those that the "
                "code can meet, with tests. If it takes no input, record one with an empty "
                "test and say so."
            )
        return found[:20]

    def run_checks(self, arguments):
        if not self.repository.edits:
            raise Refused("Nothing was changed yet.")
        if self.rounds >= self.job["rounds"]:
            raise Refused("No check run is left.")
        if self.repository.edits in self.failed:
            raise Refused(
                "These exact changes already failed a check, so nothing was run. Correct the "
                "cause of the failure first."
            )
        # Tests written by the agent prove nothing about what it did not think of. If it may
        # write some, it must first say what they cover.
        if self.job["may_write_tests"] and self.reminders < MAX_CASE_REMINDERS:
            gaps = self.gaps()
            if gaps:
                self.reminders += 1
                raise Refused(
                    "Nothing was run yet, and this used no check run. First complete the "
                    "tests and record_cases: " + " | ".join(gaps)
                )
        if self.job["may_write_tests"] and not self.reviewed:
            self.reviewed = True
            raise Refused(REVIEW)
        for path in self.repository.edits:
            if path in self.repository.original:
                self._remember({path: self.repository.edits[path]})
        # A failing expectation is easier to remove than to meet, which is said once and,
        # if it stays, shown to the owner.
        dropped = self._dropped(self.repository.edits) - self.warned
        if dropped:
            self.warned |= dropped
            raise Refused(
                "Not run yet, and this used no check run. These expectations were in the tests "
                "before and are now gone, changed, or commented out: "
                + " | ".join(sorted(line for _, line in dropped)[:MAX_DROPPED])
                + " Restore each one and correct the code instead, unless the task or the plan "
                "shows that the expectation itself was wrong. Then call run_checks again."
            )
        try:
            self.repository.materialize()
        except OSError:
            raise Stopped("workspace_failed") from None
        results = [
            run_check(check, self.repository, self.remaining) for check in self.job["checks"]
        ]
        results = [result for result in results if result]
        self.rounds += 1
        self.checked = dict(self.repository.edits)
        self._remember(self.checked)
        self.passed = all(result["passed"] for result in results)
        answer = {
            "all_passed": self.passed,
            "check_runs_left": self.job["rounds"] - self.rounds,
            "results": results,
        }
        if self.passed:
            self.accepted = self.checked
            return answer
        self.failed.append(self.checked)
        for result in results:
            if not result["passed"]:
                result["failing_lines"] = failing_lines(result)
        if self.rounds >= self.job["rounds"]:
            self.done = True  # Nothing may be corrected any more.
        answer["next"] = (
            "Failed: " + "; ".join(r["check"] for r in results if not r["passed"]) + ". Find the "
            "cause in the output. A test stops at its first failed assertion, so compare every "
            "other expectation in the tests with the code too, before the next run."
        )
        return answer

    def finish(self, arguments):
        summary = self._text(arguments, "summary")
        if self.repository.edits != self.checked:
            # The last version must have been checked, also if the model forgot to.
            answer = self.run_checks({})
            if not self.passed:
                self.summary = summary
                return {**answer, "error": "Not finished: a check failed."}
        elif self.checked is None:
            raise Refused("Nothing was changed yet.")
        elif not self.passed:
            raise Refused("Not finished: a check failed. Correct it first.")
        self.summary = summary
        self.done = True
        return {"ok": True}


def main():
    with open(sys.argv[1], encoding="utf-8") as file:
        job = json.load(file)
    os.umask(0o022)
    try:
        report = Agent(job).run()
    except Exception as error:  # Only the kind of error leaves: its text may hold code.
        report = {"stop": "crashed", "error": type(error).__name__[:60]}
    sys.stdout.buffer.write(json.dumps(report, ensure_ascii=False).encode("utf-8", "replace"))


if __name__ == "__main__":
    main()
