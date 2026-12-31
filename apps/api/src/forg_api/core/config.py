from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


DEFAULT_DATABASE_PATH = Path(__file__).resolve().parents[3] / "data" / "forg.db"


class Settings(BaseSettings):
    environment: str = "development"
    api_host: str = "127.0.0.1"
    api_port: int = 8000
    log_level: str = "info"
    web_origin: str = "http://localhost:3000"
    database_path: str = str(DEFAULT_DATABASE_PATH)
    # Which WorkOS application access tokens must belong to. An identifier, not a secret.
    # Without it the API refuses every request.
    workos_client_id: str | None = Field(
        default=None,
        pattern=r"^client_[A-Za-z0-9]+$",
        validation_alias="WORKOS_CLIENT_ID",
    )
    # A secret. Reads verified GitHub identities and ends sessions of suspended accounts.
    workos_api_key: SecretStr | None = Field(
        default=None, validation_alias="WORKOS_API_KEY"
    )
    # "public" lets every GitHub user register; "invite_only" lets nobody new in without
    # an invitation. People who already have access keep it either way.
    signup_mode: Literal["public", "invite_only"] = "public"
    # Permanent numeric GitHub user IDs, separated by commas. The only way to become an
    # administrator.
    admin_github_ids: str = Field(default="", pattern=r"^\s*(\d+\s*(,\s*\d+\s*)*)?$")
    # Addresses whose X-Forwarded-For header is believed: those of the web app.
    trusted_proxies: str = "127.0.0.1,::1"

    # The GitHub App that reads repositories. Unrelated to signing in through WorkOS.
    # Without all of these, connecting GitHub is off and everything else works.
    github_app_client_id: str | None = None
    github_app_client_secret: SecretStr | None = None
    github_app_slug: str | None = Field(default=None, pattern=r"^[A-Za-z0-9-]+$")
    # A file that only the API can read. The key itself never goes in the settings.
    github_app_private_key_path: str | None = None
    # A secret: 32 random bytes in base64. Encrypts the stored GitHub tokens.
    credential_key: SecretStr | None = None

    # Limits for each account, shared by all API workers. 0 blocks the action.
    limit_auth_failures_per_ip: int = Field(default=30, ge=0)  # In 10 minutes.
    limit_invitation_attempts_per_user: int = Field(default=5, ge=0)  # In an hour.
    limit_invitation_attempts_per_ip: int = Field(default=20, ge=0)  # In an hour.
    limit_tasks_per_hour: int = Field(default=30, ge=0)
    limit_repository_imports_per_hour: int = Field(default=10, ge=0)
    limit_github_connections_per_hour: int = Field(default=20, ge=0)
    limit_github_requests_per_hour: int = Field(default=300, ge=0)
    limit_indexing_batches_per_hour: int = Field(default=120, ge=0)
    limit_plans_per_hour: int = Field(default=20, ge=0)
    # What the shared Gemini and Pinecone accounts may be used for in 24 hours, so that
    # neither one person nor many new accounts can use them up.
    limit_plans_per_user_per_day: int = Field(default=60, ge=0)
    limit_plans_per_day: int = Field(default=300, ge=0)  # Everybody together.
    # Of those, accounts that are less than a day old, together.
    limit_plans_of_new_accounts_per_day: int = Field(default=150, ge=0)
    limit_indexing_batches_per_user_per_day: int = Field(default=600, ge=0)
    limit_indexing_batches_per_day: int = Field(default=3_000, ge=0)
    # Any request to the API. The dashboard makes well under one a second.
    limit_requests_per_minute: int = Field(default=600, ge=0)
    limit_executions_per_day: int = Field(default=10, ge=0)  # Connectivity checks.
    # Coding executions in 24 hours. An accepted one counts even if it fails later.
    limit_coding_executions_per_user_per_day: int = Field(default=3, ge=0)
    limit_coding_executions_per_day: int = Field(default=20, ge=0)  # Everybody together.
    max_concurrent_plans_per_user: int = Field(default=1, ge=0)
    max_concurrent_plans: int = Field(default=4, ge=0)
    max_active_executions_per_user: int = Field(default=1, ge=0)
    max_active_executions: int = Field(default=2, ge=0)
    repository_workspace_root: str | None = Field(
        default=None, validation_alias="FORG_WORKSPACE_ROOT"
    )
    repository_storage_root: str = Field(
        default=str(Path.home() / ".forg" / "repository-snapshots"),
        validation_alias="FORG_REPOSITORY_STORAGE_ROOT",
    )
    repository_upload_max_bytes: int = Field(
        default=50 * 1024 * 1024,
        gt=0,
        le=500 * 1024 * 1024,
        validation_alias="FORG_REPOSITORY_UPLOAD_MAX_BYTES",
    )
    repository_extracted_max_bytes: int = Field(
        default=250 * 1024 * 1024,
        gt=0,
        le=2 * 1024 * 1024 * 1024,
        validation_alias="FORG_REPOSITORY_EXTRACTED_MAX_BYTES",
    )
    repository_max_files: int = Field(
        default=10_000,
        gt=0,
        le=100_000,
        validation_alias="FORG_REPOSITORY_MAX_FILES",
    )
    repository_max_compression_ratio: int = Field(
        default=100,
        gt=0,
        le=1_000,
        validation_alias="FORG_REPOSITORY_MAX_COMPRESSION_RATIO",
    )
    repository_intake_max_concurrent: int = Field(
        default=2,
        gt=0,
        le=16,
        validation_alias="FORG_REPOSITORY_INTAKE_MAX_CONCURRENT",
    )
    repository_storage_max_bytes: int = Field(
        default=2 * 1024 * 1024 * 1024,
        gt=0,
        le=100 * 1024 * 1024 * 1024,
        validation_alias="FORG_REPOSITORY_STORAGE_MAX_BYTES",
    )
    repository_storage_max_snapshots: int = Field(
        default=1_000,
        gt=0,
        le=100_000,
        validation_alias="FORG_REPOSITORY_STORAGE_MAX_SNAPSHOTS",
    )
    # What one account may keep of the storage above.
    repository_storage_max_bytes_per_user: int = Field(
        default=512 * 1024 * 1024,
        gt=0,
        le=100 * 1024 * 1024 * 1024,
        validation_alias="FORG_REPOSITORY_STORAGE_MAX_BYTES_PER_USER",
    )
    repository_storage_max_snapshots_per_user: int = Field(
        default=100,
        gt=0,
        le=100_000,
        validation_alias="FORG_REPOSITORY_STORAGE_MAX_SNAPSHOTS_PER_USER",
    )
    # A folder for daily copies of the database. Empty: the API makes none.
    backup_directory: str | None = None
    backup_keep: int = Field(default=14, ge=1, le=365)
    repository_staging_max_bytes: int = Field(
        default=512 * 1024 * 1024,
        gt=0,
        le=100 * 1024 * 1024 * 1024,
        validation_alias="FORG_REPOSITORY_STAGING_MAX_BYTES",
    )
    repository_max_central_directory_bytes: int = Field(
        default=8 * 1024 * 1024,
        gt=0,
        le=64 * 1024 * 1024,
        validation_alias="FORG_REPOSITORY_MAX_CENTRAL_DIRECTORY_BYTES",
    )
    repository_stale_artifact_seconds: int = Field(
        default=3_600,
        ge=0,
        le=30 * 24 * 60 * 60,
        validation_alias="FORG_REPOSITORY_STALE_ARTIFACT_SECONDS",
    )
    ai_provider: Literal["gemini", "openai"] = Field(
        default="gemini", validation_alias="AI_PROVIDER"
    )
    gemini_api_key: SecretStr | None = Field(
        default=None, validation_alias="GEMINI_API_KEY"
    )
    gemini_model: str = Field(
        default="gemini-3.5-flash-lite",
        min_length=1,
        max_length=100,
        validation_alias="GEMINI_MODEL",
    )
    # How much the model thinks before it answers. The default model thinks as little as it
    # can unless asked, which made it miss rules. Empty leaves it to the model, also for
    # models that do not know this parameter.
    gemini_thinking_level: Literal["", "minimal", "low", "medium", "high", "xhigh"] = Field(
        default="high", validation_alias="GEMINI_THINKING_LEVEL"
    )
    gemini_timeout_seconds: float = Field(
        default=90, ge=5, le=300, validation_alias="GEMINI_TIMEOUT_SECONDS"
    )
    gemini_coding_timeout_seconds: float = Field(
        default=150, ge=5, le=600, validation_alias="GEMINI_CODING_TIMEOUT_SECONDS"
    )
    # Repeated requests after a busy model or a limit per minute, and how long one answer
    # may wait for such a limit in total. An exhausted quota is never retried.
    gemini_max_retries: int = Field(
        default=3, ge=0, le=5, validation_alias="GEMINI_MAX_RETRIES"
    )
    gemini_rate_limit_wait_seconds: float = Field(
        default=60, ge=0, le=300, validation_alias="GEMINI_RATE_LIMIT_WAIT_SECONDS"
    )
    openai_api_key: SecretStr | None = Field(
        default=None, validation_alias="OPENAI_API_KEY"
    )
    openai_model: str = Field(
        default="gpt-4.1-mini",
        min_length=1,
        max_length=100,
        validation_alias="OPENAI_MODEL",
    )
    pinecone_api_key: SecretStr | None = Field(
        default=None, validation_alias="PINECONE_API_KEY"
    )
    pinecone_index_name: str = Field(
        default="forg-knowledge",
        min_length=1,
        max_length=45,
        pattern=r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$",
        validation_alias="PINECONE_INDEX_NAME",
    )
    pinecone_enabled: bool = Field(
        default=False, validation_alias="PINECONE_ENABLED"
    )
    pinecone_cloud: Literal["aws", "gcp", "azure"] | None = Field(
        default=None, validation_alias="PINECONE_CLOUD"
    )
    pinecone_region: str | None = Field(
        default=None, min_length=1, max_length=64, validation_alias="PINECONE_REGION"
    )
    sandbox_enabled: bool = Field(
        default=False, validation_alias="FORG_SANDBOX_ENABLED"
    )
    sandbox_provider: str = Field(
        default="sprites", validation_alias="FORG_SANDBOX_PROVIDER"
    )
    # Kill switch for real remote execution, in addition to sandbox_enabled. A token
    # alone never enables anything.
    sprites_enabled: bool = Field(default=False, validation_alias="SPRITES_ENABLED")
    # Whether coding executions may work on repositories that people connected. While it is
    # off, only FORG's own synthetic test repositories can be used, and not through the API.
    coding_on_connected_repositories: bool = Field(
        default=False, validation_alias="FORG_CODING_ON_CONNECTED_REPOSITORIES"
    )
    # Where the coding agent's loop runs. "sprite" runs it inside the Sprite, where it calls
    # the model through a Sprites connector and holds no key. "backend" is the older loop in
    # this process. One never falls back to the other.
    agent_runtime: Literal["sprite", "backend"] = "sprite"
    # Public repositories that the agent in a Sprite may read through the GitHub connector,
    # separated by commas. Empty switches this off. Developers' own repositories never go
    # through this connector: its credential is shared by the whole organization.
    agent_github_repositories: str = Field(
        default="nodejs/node",
        max_length=500,
        pattern=r"^\s*([A-Za-z0-9-]+/[A-Za-z0-9_.-]+\s*(,\s*[A-Za-z0-9-]+/[A-Za-z0-9_.-]+\s*)*)?$",
    )
    fly_api_token: SecretStr | None = Field(
        default=None, validation_alias="FLY_API_TOKEN"
    )
    # Sprites uses its own organization token; a Fly.io API token is rejected.
    sprites_api_token: SecretStr | None = Field(
        default=None, validation_alias="SPRITES_TOKEN"
    )
    sprites_api_base_url: str = Field(
        default="https://api.sprites.dev/v1",
        min_length=1,
        max_length=500,
        validation_alias=AliasChoices(
            "SPRITES_API_BASE_URL", "FORG_SPRITES_API_BASE_URL"
        ),
    )
    sprites_api_version: str = Field(
        default="2026-12-01",
        pattern=r"^\d{4}-\d{2}-\d{2}$",
        validation_alias=AliasChoices(
            "SPRITES_API_VERSION", "FORG_SPRITES_API_VERSION"
        ),
    )
    sprites_request_timeout_seconds: float = Field(
        default=30.0,
        gt=0,
        le=600.0,
        validation_alias="FORG_SPRITES_REQUEST_TIMEOUT_SECONDS",
    )
    sprites_command_timeout_seconds: float = Field(
        default=300.0,
        gt=0,
        le=600.0,
        validation_alias="FORG_SPRITES_COMMAND_TIMEOUT_SECONDS",
    )
    # Kept for compatibility: Sprites 2 runs only in iad and accepts no region, so
    # the provider rejects any other value instead of ignoring it.
    sprites_region: str = Field(
        default="iad",
        pattern=r"^[a-z]{3}$",
        validation_alias="FORG_SPRITES_REGION",
    )

    @field_validator(
        "workos_client_id",
        "workos_api_key",
        "github_app_client_id",
        "github_app_client_secret",
        "github_app_slug",
        "github_app_private_key_path",
        "credential_key",
        "backup_directory",
        "openai_api_key",
        "gemini_api_key",
        "pinecone_api_key",
        "fly_api_token",
        "sprites_api_token",
        mode="before",
    )
    @classmethod
    def normalize_openai_api_key(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip() or None
        return value

    @field_validator("gemini_model", mode="before")
    @classmethod
    def normalize_gemini_model(cls, value: object) -> object:
        # Google's own lists name models "models/<name>", but its addresses add that part.
        return value.strip().removeprefix("models/") if isinstance(value, str) else value

    @field_validator("sandbox_provider", mode="before")
    @classmethod
    def normalize_sandbox_provider(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("sprites_api_base_url")
    @classmethod
    def validate_sprites_api_base_url(cls, value: str) -> str:
        # The Sprites token is sent to this origin, so require a plain HTTPS URL.
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or any(character.isspace() for character in value)
        ):
            raise ValueError(
                "SPRITES_API_BASE_URL must be an HTTPS URL without credentials, "
                "query, or fragment."
            )
        return value.rstrip("/")

    @field_validator("pinecone_region", mode="before")
    @classmethod
    def normalize_pinecone_region(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip() or None
        return value

    @field_validator("pinecone_cloud", mode="before")
    @classmethod
    def normalize_pinecone_cloud(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().lower() or None
        return value

    model_config = SettingsConfigDict(
        env_prefix="FORG_",
        env_file="../../.env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @property
    def administrators(self) -> frozenset[str]:
        return frozenset(
            str(int(item)) for item in self.admin_github_ids.split(",") if item.strip()
        )

    @property
    def missing_github_app_settings(self) -> list[str]:
        names = (
            "github_app_client_id",
            "github_app_client_secret",
            "github_app_slug",
            "github_app_private_key_path",
            "credential_key",
        )
        return [f"FORG_{name.upper()}" for name in names if not getattr(self, name)]

    @property
    def trusted_proxy_addresses(self) -> frozenset[str]:
        return frozenset(item.strip() for item in self.trusted_proxies.split(","))

    @property
    def cors_origins(self) -> list[str]:
        return [self.web_origin]


@lru_cache
def get_settings() -> Settings:
    return Settings()
