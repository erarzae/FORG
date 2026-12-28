from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


DEFAULT_DATABASE_PATH = Path(__file__).resolve().parents[3] / "data" / "forg.db"


class Settings(BaseSettings):
    environment: str = "development"
    api_host: str = "127.0.0.1"
    api_port: int = 8000
    log_level: str = "info"
    web_origin: str = "http://localhost:3000"
    database_path: str = str(DEFAULT_DATABASE_PATH)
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
        validation_alias="FORG_SPRITES_API_BASE_URL",
    )
    sprites_api_version: str = Field(
        default="2026-12-01",
        pattern=r"^\d{4}-\d{2}-\d{2}$",
        validation_alias="FORG_SPRITES_API_VERSION",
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
    sprites_region: str = Field(
        default="iad",
        pattern=r"^[a-z]{3}$",
        validation_alias="FORG_SPRITES_REGION",
    )

    @field_validator(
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
                "FORG_SPRITES_API_BASE_URL must be an HTTPS URL without credentials, "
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
    def cors_origins(self) -> list[str]:
        return [self.web_origin]


@lru_cache
def get_settings() -> Settings:
    return Settings()
