from datetime import datetime
from enum import StrEnum
from pathlib import PurePosixPath
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SandboxId = Annotated[str, Field(min_length=1, max_length=255)]
ProviderId = Annotated[str, Field(min_length=1, max_length=64)]
TimeoutSeconds = Annotated[float, Field(gt=0, allow_inf_nan=False)]

_ENVIRONMENT_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


# The most output any command may keep, for each of stdout and stderr.
MAX_COMMAND_OUTPUT_BYTES = 1024 * 1024


class SandboxStatus(StrEnum):
    """Provider-neutral lifecycle; adapters map their own states onto these."""

    PROVISIONING = "provisioning"
    RUNNING = "running"
    STOPPED = "stopped"
    DELETING = "deleting"
    ERROR = "error"
    UNKNOWN = "unknown"


class _SandboxModel(BaseModel):
    # Rejected values may be secrets, so validation messages must not repeat them.
    model_config = ConfigDict(
        extra="forbid", frozen=True, hide_input_in_errors=True
    )


class SandboxErrorInfo(_SandboxModel):
    """Sanitized failure details; never raw provider responses."""

    code: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    message: str = Field(min_length=1, max_length=500)


class SandboxCreateRequest(_SandboxModel):
    name: str = Field(pattern=r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
    region: str | None = Field(default=None, min_length=1, max_length=50)


class SandboxInfo(_SandboxModel):
    sandbox_id: SandboxId
    provider: ProviderId
    name: str = Field(min_length=1, max_length=255)
    status: SandboxStatus
    region: str | None = None
    created_at: datetime | None = None
    error: SandboxErrorInfo | None = None


class _NetworkRule(_SandboxModel):
    @model_validator(mode="before")
    @classmethod
    def refuse_null(cls, data: object) -> object:
        # Leaving a field out is documented; null is not, so it is not guessed at.
        if isinstance(data, dict) and None in data.values():
            raise ValueError("A network rule field cannot be null.")
        return data


class SandboxDomainRule(_NetworkRule):
    """Allow or deny a name, a ``*.`` wildcard, or ``*`` for everything."""

    domain: str = Field(min_length=1, max_length=255)
    action: Literal["allow", "deny"]
    methods: tuple[str, ...] | None = None
    paths: tuple[str, ...] | None = None


class SandboxPresetRule(_NetworkRule):
    """Allow a list of domains maintained by the provider."""

    include: str = Field(min_length=1, max_length=64)


class SandboxAddressRule(_NetworkRule):
    """Allow non-HTTP traffic to an address."""

    address: str = Field(min_length=1, max_length=255)
    protocol: Literal["tcp", "udp", "icmp"]
    port: int | None = Field(default=None, ge=1, le=65535)


class SandboxNetworkPolicy(_SandboxModel):
    """Outbound network rules. No rules at all means unrestricted access.

    Equality is exact, including rule order: two policies that merely might behave
    alike are different.
    """

    rules: tuple[SandboxDomainRule | SandboxPresetRule | SandboxAddressRule, ...]


DENY_ALL_NETWORK_POLICY = SandboxNetworkPolicy(
    rules=(SandboxDomainRule(domain="*", action="deny"),)
)


# The most that Sprites 2 accepts in one file write.
MAX_FILE_WRITE_BYTES = 16 * 1024 * 1024
# Providers write files as root, so writes are confined to this one directory.
# FORG generates the names of its temporary sandboxes, and permanent ones never look like
# this. Before 30 December 2026 the names had no "task-".
TASK_NAME_PREFIX = "forg-task-"
TASK_NAME = re.compile(r"forg-(?:task-)?[0-9a-f]{32}")
STAGING_ROOT = "/var/lib/forg-transfer"


class SandboxFile(_SandboxModel):
    """One file to write below ``STAGING_ROOT``, readable only by its owner."""

    path: str = Field(min_length=2, max_length=1024)
    # Repository content is kept out of repr().
    content: bytes = Field(max_length=MAX_FILE_WRITE_BYTES, repr=False)

    @field_validator("path")
    @classmethod
    def validate_path(cls, value: str) -> str:
        parts = value.split("/")
        if (
            parts[0] != ""
            or any(part in ("", ".", "..") for part in parts[1:])
            or not value.isprintable()
        ):
            raise ValueError("A sandbox file needs a plain absolute POSIX path.")
        if not value.startswith(f"{STAGING_ROOT}/"):
            raise ValueError("A sandbox file must be inside the staging directory.")
        return value


class SandboxCommand(_SandboxModel):
    """One program invocation as argv, so callers never rely on shell parsing.

    It runs as the image's default user and cannot ask for another one.
    """

    argv: tuple[str, ...] = Field(min_length=1, max_length=128)
    working_directory: str | None = Field(default=None, max_length=1024)
    user: None = None
    # Values may be sensitive, so they are excluded from repr().
    environment: dict[str, str] = Field(
        default_factory=dict, max_length=64, repr=False
    )
    # None means the provider's configured command timeout.
    timeout_seconds: TimeoutSeconds | None = None
    # For each of stdout and stderr; None means the global maximum.
    max_output_bytes: int | None = Field(
        default=None, ge=1, le=MAX_COMMAND_OUTPUT_BYTES
    )

    # What the provider is asked for. It differs from the command itself only when FORG
    # wraps the command to take privileges away.
    @property
    def wire_argv(self) -> tuple[str, ...]:
        return self.argv

    @property
    def wire_user(self) -> str | None:
        return self.user

    @property
    def wire_environment(self) -> dict[str, str]:
        return self.environment

    @field_validator("argv")
    @classmethod
    def validate_argv(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value[0].strip():
            raise ValueError("A sandbox command requires a program name.")
        if any("\x00" in argument for argument in value):
            raise ValueError("Sandbox command arguments cannot contain NUL bytes.")
        return value

    @field_validator("working_directory")
    @classmethod
    def validate_working_directory(cls, value: str | None) -> str | None:
        if value is None:
            return None
        path = PurePosixPath(value)
        if not path.is_absolute() or ".." in path.parts or "\x00" in value:
            raise ValueError(
                "Sandbox working directory must be an absolute POSIX path without traversal."
            )
        return value

    @field_validator("environment")
    @classmethod
    def validate_environment(cls, value: dict[str, str]) -> dict[str, str]:
        if any(not _ENVIRONMENT_NAME.fullmatch(name) for name in value):
            raise ValueError("Sandbox environment variable names are invalid.")
        if any("\x00" in item for item in value.values()):
            raise ValueError("Sandbox environment values cannot contain NUL bytes.")
        return value


class RootSandboxCommand(SandboxCommand):
    """A command that runs as root. Only FORG's own fixed scripts are.

    None of them runs anything from the repository.
    """

    user: Literal["root"] = "root"  # type: ignore[assignment]


# A user and group that no image defines. It has no password entry, no groups, and owns
# nothing but the workspace and its own home directory.
RUN_USER = "64137:64137"

# Starts as root inside new namespaces, hides everything through which the sandbox can be
# managed, and gives up root for good before it starts the command. Sprites' management
# socket is open to every user, so a user without privileges is not enough: a service
# started through it would run as a user that can become root. If any step fails, the
# command does not start.
#
# The network namespace has only a loopback device. The provider's deny-all policy still
# applies outside it. All processes end with the command, because its namespace does.
ISOLATE_SCRIPT = """\
set -eu
trap 'exit 125' EXIT
for place in /.sprite /.fly /run /tmp /var/tmp /dev/shm; do
  if [ -d "$place" ] && [ ! -L "$place" ]; then
    case $place in
      /tmp|/var/tmp|/dev/shm) options=mode=1777,size=1g ;;
      *) options=mode=0755,size=1m,noexec ;;
    esac
    /usr/bin/mount -t tmpfs -o "nosuid,nodev,$options" tmpfs "$place"
  fi
done
/usr/sbin/ip link set lo up
user=$1
shift
exec /usr/bin/prlimit --core=0 --nproc=1024 -- \\
  /usr/bin/setpriv --reuid="${user%:*}" --regid="${user#*:}" --clear-groups \\
  --bounding-set=-all --inh-caps=-all --ambient-caps=-all --no-new-privs -- \\
  /usr/bin/env -i "PATH=$PATH" LANG=C.UTF-8 "$@"
"""
_NAMESPACES = (
    "/usr/bin/unshare",
    "--mount",
    "--pid",
    "--net",
    "--ipc",
    "--uts",
    "--fork",
    "--kill-child",
    "--mount-proc",
    "--",
)


class RepositorySandboxCommand(SandboxCommand):
    """A command that may run code from the repository, isolated and unprivileged.

    It sees only its own environment variables, which must therefore hold no secrets.
    """

    user: Literal["64137:64137"] = RUN_USER  # type: ignore[assignment]

    @field_validator("argv")
    @classmethod
    def validate_program(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        # env(1) would read these as something other than a program.
        if "=" in value[0] or value[0].startswith("-"):
            raise ValueError("The program name is not allowed.")
        return value

    @property
    def wire_argv(self) -> tuple[str, ...]:
        variables = (f"{name}={value}" for name, value in self.environment.items())
        return (
            *_NAMESPACES,
            *("/bin/sh", "-c", ISOLATE_SCRIPT, "forg-run", RUN_USER),
            *variables,
            *self.argv,
        )

    @property
    def wire_user(self) -> str | None:
        return "root"

    @property
    def wire_environment(self) -> dict[str, str]:
        return {}


class SandboxCommandResult(_SandboxModel):
    sandbox_id: SandboxId
    provider: ProviderId
    exit_code: int | None = None
    # Command output is untrusted and may contain secrets; keep it out of repr().
    stdout: str = Field(default="", repr=False)
    stderr: str = Field(default="", repr=False)
    output_truncated: bool = False
    timed_out: bool = False
    timeout_seconds: TimeoutSeconds
    duration_ms: int | None = Field(default=None, ge=0)
    error: SandboxErrorInfo | None = None

    @model_validator(mode="after")
    def require_known_outcome(self) -> "SandboxCommandResult":
        if self.exit_code is None and not self.timed_out and self.error is None:
            raise ValueError(
                "A command result requires an exit code, a timeout, or an error."
            )
        return self

    @property
    def succeeded(self) -> bool:
        return self.exit_code == 0 and not self.timed_out and self.error is None
