from hashlib import sha256
import re
from typing import Any, Literal

from pydantic import BaseModel

from forg_api.core.config import Settings

KnowledgeCategory = Literal[
    "project-code", "project-docs", "project-memory", "global-memory"
]
ProjectContentCategory = Literal["project-code", "project-docs"]

KNOWLEDGE_CATEGORIES: tuple[KnowledgeCategory, ...] = (
    "project-code",
    "project-docs",
    "project-memory",
    "global-memory",
)
# Repository content was kept in these, shared by everybody, before each developer got
# namespaces of their own. Nothing is written to or read from them any more; their content
# stays until its owner deletes the repository.
LEGACY_NAMESPACES: tuple[ProjectContentCategory, ...] = ("project-code", "project-docs")
# The owner of tasks from before accounts existed, which no signed-in user can open.
UNOWNED = "unowned"
CONTENT_FIELD = "content"
EMBEDDING_MODEL = "text-embedding-3-small"
EMBEDDING_DIMENSION = 1536
EMBEDDING_PROCESSING_LOCATION = "global"
DOCUMENTS_PER_UPSERT = 96
DOCUMENT_IDS_PER_DELETE = 500


def project_identity(owner_id: str, repository_id: str) -> str:
    """Name one developer's project. The same repository of another has another name."""
    value = f"forg-project-v2\0{owner_id}\0{repository_id}".encode("utf-8")
    return "project-" + sha256(value).hexdigest()[:32]


class PineconeUnavailable(RuntimeError):
    """Pinecone is not configured or is unavailable."""


class IncompatibleIndex(RuntimeError):
    """The configured index exists but does not match FORG's schema."""


def failure_message(error: Exception) -> str:
    """Explain a failed request without provider text, which may hold request details."""
    from pinecone import errors

    if isinstance(error, PineconeUnavailable):
        return "Pinecone is disabled or not configured."
    if isinstance(error, errors.UnauthorizedError):
        return "Pinecone rejected the API key."
    if isinstance(error, errors.ForbiddenError):
        return "The Pinecone API key does not have permission to do this."
    if isinstance(error, errors.NotFoundError):
        return "The configured Pinecone index was not found."
    if isinstance(error, errors.RateLimitError):
        return "Pinecone's rate or usage limit was reached."
    if isinstance(error, errors.PaymentRequiredError):
        return "Pinecone refused the request because of the account's billing or plan."
    if isinstance(error, TimeoutError):
        return "Pinecone did not answer in time."
    if isinstance(error, (errors.PineconeConnectionError, ConnectionError)):
        return "Pinecone could not be reached."
    if isinstance(error, errors.ServiceError):
        return "Pinecone had an internal error."
    if isinstance(error, errors.ApiError):
        return "Pinecone rejected the request."
    return "The Pinecone request failed unexpectedly."


def failure_log_detail(error: Exception) -> str:
    """Identify an error for the log by type and HTTP status only."""
    status = getattr(error, "status_code", None)
    name = type(error).__name__
    return f"{name}, HTTP {status}" if isinstance(status, int) else name


class PineconeStatus(BaseModel):
    enabled: bool
    configured: bool
    connected: bool
    index_name: str
    index_exists: bool | None
    compatible: bool | None
    message: str


def _schema() -> dict[str, Any]:
    from pinecone import SchemaBuilder

    return (
        SchemaBuilder()
        .add_string_field(
            name=CONTENT_FIELD,
            full_text_search={"language": "en"},
            embed={
                "model": EMBEDDING_MODEL,
                "dimension": EMBEDDING_DIMENSION,
                "processing_location": EMBEDDING_PROCESSING_LOCATION,
                "write_parameters": {"truncate": "END"},
                "read_parameters": {"truncate": "END"},
            },
        )
        .build()
    )


class PineconeKnowledge:
    """Owns Pinecone setup and status, without coupling it to planning or routes."""

    def __init__(self, settings: Settings, client: Any | None = None) -> None:
        self.settings = settings
        self._client = client

    @property
    def enabled(self) -> bool:
        return self.settings.pinecone_enabled

    @property
    def configured(self) -> bool:
        return self.settings.pinecone_api_key is not None

    def _get_client(self) -> Any:
        if not self.enabled:
            raise PineconeUnavailable("Pinecone is disabled.")
        if not self.configured:
            raise PineconeUnavailable("Pinecone credentials are not configured.")
        if self._client is None:
            from pinecone import Pinecone

            self._client = Pinecone(
                api_key=self.settings.pinecone_api_key.get_secret_value()
            )
        return self._client

    def _compatible(self, index_description: Any) -> bool:
        schema = getattr(index_description, "schema", None)
        if schema is None and isinstance(index_description, dict):
            schema = index_description.get("schema")
        if hasattr(schema, "model_dump"):
            schema = schema.model_dump(exclude_none=True)
        elif hasattr(schema, "to_dict"):
            schema = schema.to_dict()
        expected = _schema()
        if not isinstance(schema, dict):
            return False
        fields = schema.get("fields", schema)
        if not isinstance(fields, dict):
            return False
        content = fields.get(CONTENT_FIELD)
        if not isinstance(content, dict):
            return False
        embed = content.get("embed", {})
        full_text = content.get("full_text_search")
        expected_field = expected["fields"][CONTENT_FIELD]
        expected_embed = expected_field["embed"]
        expected_full_text = expected_field["full_text_search"]
        return (
            isinstance(embed, dict)
            and all(embed.get(key) == value for key, value in expected_embed.items() if key not in ("write_parameters", "read_parameters"))
            and isinstance(embed.get("write_parameters"), dict)
            and all(
                embed["write_parameters"].get(key) == value
                for key, value in expected_embed["write_parameters"].items()
            )
            and isinstance(embed.get("read_parameters"), dict)
            and all(
                embed["read_parameters"].get(key) == value
                for key, value in expected_embed["read_parameters"].items()
            )
            and isinstance(full_text, dict)
            and all(full_text.get(key) == value for key, value in expected_full_text.items())
            and CONTENT_FIELD in expected["fields"]
        )

    def namespace_for(
        self, category: KnowledgeCategory, owner_id: str | None = None
    ) -> str:
        """Return the namespace of a category, which one developer has alone.

        Only global memory is shared, and it never holds repository content. The owner
        must come from FORG's records of the task, never from a request.
        """
        if category not in KNOWLEDGE_CATEGORIES:
            raise ValueError("Unknown knowledge category.")
        if category == "global-memory":
            if owner_id is not None:
                raise ValueError("Global memory belongs to no developer.")
            return category
        if not owner_id or not re.fullmatch(r"[A-Za-z0-9-]{1,64}", owner_id):
            raise ValueError("Project knowledge requires its owner.")
        return f"{category}--{owner_id}"

    def upsert_project_documents(
        self,
        category: ProjectContentCategory,
        documents: list[dict[str, Any]],
        *,
        owner_id: str,
    ) -> None:
        """Write project content using the schema-based Documents API."""
        if category not in ("project-code", "project-docs"):
            raise ValueError("Repository indexing may only write project content.")
        namespace = self.namespace_for(category, owner_id)
        if any(document.get("owner_id") != owner_id for document in documents):
            raise ValueError("Every document must name the owner of its namespace.")
        if not documents:
            return
        index = self._get_client().index(self.settings.pinecone_index_name)
        for start in range(0, len(documents), DOCUMENTS_PER_UPSERT):
            index.documents.upsert(
                namespace=namespace,
                documents=documents[start : start + DOCUMENTS_PER_UPSERT],
            )

    def delete_project_documents(
        self, category: ProjectContentCategory, document_ids: list[str], *, owner_id: str
    ) -> None:
        """Delete only known document IDs from the matching project-content namespace."""
        if category not in ("project-code", "project-docs"):
            raise ValueError("Repository indexing may only delete project content.")
        namespace = self.namespace_for(category, owner_id)
        if not document_ids:
            return
        index = self._get_client().index(self.settings.pinecone_index_name)
        for start in range(0, len(document_ids), DOCUMENT_IDS_PER_DELETE):
            index.documents.delete(
                namespace=namespace,
                ids=document_ids[start : start + DOCUMENT_IDS_PER_DELETE],
            )

    def delete_repository(
        self, repository_id: str, *, owner_id: str, legacy_project_id: str | None = None
    ) -> None:
        """Delete everything indexed from one snapshot, also what no record mentions.

        ``legacy_project_id`` also removes it from the namespaces used before version 16.
        Pinecone accepts a deletion at once and carries it out a little later.
        """
        from pinecone.errors import NotFoundError

        if not re.fullmatch(r"[0-9a-f]{32}", repository_id):
            raise ValueError("Repository identity is invalid.")
        targets: list[tuple[str, dict[str, Any]]] = [
            (
                self.namespace_for(category, owner_id),
                {
                    "$and": [
                        {"owner_id": {"$eq": owner_id}},
                        {"repository_id": {"$eq": repository_id}},
                    ]
                },
            )
            for category in ("project-code", "project-docs", "project-memory")
        ]
        if legacy_project_id is not None:
            targets += [
                (
                    namespace,
                    {
                        "$and": [
                            {"project_id": {"$eq": legacy_project_id}},
                            {"repository_id": {"$eq": repository_id}},
                        ]
                    },
                )
                for namespace in LEGACY_NAMESPACES
            ]
        client = self._get_client()
        if not client.indexes.exists(self.settings.pinecone_index_name):
            return
        index = client.index(self.settings.pinecone_index_name)
        for namespace, condition in targets:
            try:
                index.documents.delete(namespace=namespace, filter=condition)
            except NotFoundError:
                continue  # Nothing was ever written to this namespace.

    def search_project_documents(
        self,
        category: ProjectContentCategory,
        *,
        query: str,
        owner_id: str,
        project_id: str,
        repository_id: str,
        top_k: int,
        timeout: float = 8.0,
    ) -> Any:
        """Search one namespace of one developer, with every identity filter enforced."""
        if category not in ("project-code", "project-docs"):
            raise ValueError("Repository retrieval may only search project content.")
        if not project_id or not repository_id or not query.strip():
            raise ValueError("Repository search requires identity and query text.")
        index = self._get_client().index(self.settings.pinecone_index_name)
        return index.documents.search(
            namespace=self.namespace_for(category, owner_id),
            score_by=[{"type": "embed", "field": CONTENT_FIELD, "query": query}],
            top_k=top_k,
            filter={
                "$and": [
                    {"owner_id": {"$eq": owner_id}},
                    {"project_id": {"$eq": project_id}},
                    {"repository_id": {"$eq": repository_id}},
                ]
            },
            include_fields=[
                CONTENT_FIELD,
                "owner_id",
                "project_id",
                "repository_id",
                "category",
                "source_path",
                "content_hash",
                "language",
                "start_line",
                "end_line",
            ],
            timeout=timeout,
        )

    def provision(self) -> None:
        """Create the configured schema only when absent; never mutate an existing index."""
        client = self._get_client()
        indexes = client.indexes
        if indexes.exists(self.settings.pinecone_index_name):
            description = indexes.describe(self.settings.pinecone_index_name)
            if not self._compatible(description):
                raise IncompatibleIndex(
                    f"Pinecone index '{self.settings.pinecone_index_name}' has an incompatible schema."
                )
            return

        cloud = self.settings.pinecone_cloud
        region = self.settings.pinecone_region
        if not cloud or not region:
            raise PineconeUnavailable(
                "PINECONE_CLOUD and PINECONE_REGION are required to create the index."
            )
        indexes.create(
            name=self.settings.pinecone_index_name,
            schema=_schema(),
            deployment={
                "deployment_type": "managed",
                "cloud": cloud,
                "region": region,
            },
            read_capacity={"mode": "OnDemand"},
        )

    def status(self) -> PineconeStatus:
        if not self.enabled:
            return PineconeStatus(
                enabled=False,
                configured=self.configured,
                connected=False,
                index_name=self.settings.pinecone_index_name,
                index_exists=None,
                compatible=None,
                message="Pinecone is disabled.",
            )
        if not self.configured:
            return PineconeStatus(
                enabled=True,
                configured=False,
                connected=False,
                index_name=self.settings.pinecone_index_name,
                index_exists=None,
                compatible=None,
                message="Pinecone credentials are not configured.",
            )
        try:
            client = self._get_client()
            exists = client.indexes.exists(self.settings.pinecone_index_name)
            compatible = (
                self._compatible(client.indexes.describe(self.settings.pinecone_index_name))
                if exists
                else None
            )
            return PineconeStatus(
                enabled=True,
                configured=True,
                connected=True,
                index_name=self.settings.pinecone_index_name,
                index_exists=exists,
                compatible=compatible,
                message=(
                    "Index schema is compatible."
                    if compatible
                    else "Index is not provisioned."
                    if not exists
                    else "Index schema is incompatible."
                ),
            )
        except Exception:
            # Do not surface provider exception text; it may contain request details.
            return PineconeStatus(
                enabled=True,
                configured=True,
                connected=False,
                index_name=self.settings.pinecone_index_name,
                index_exists=None,
                compatible=None,
                message="Pinecone is unavailable.",
            )

    def validate_metadata(
        self,
        category: KnowledgeCategory,
        *,
        owner_id: str | None = None,
        project_id: str | None = None,
        record_type: str,
        source_path: str | None = None,
        repository_id: str | None = None,
        commit_id: str | None = None,
        task_id: str | None = None,
    ) -> dict[str, str]:
        if category not in KNOWLEDGE_CATEGORIES:
            raise ValueError("Unknown knowledge category.")
        if category != "global-memory" and not project_id:
            raise ValueError("Project knowledge requires project_id.")
        if category != "global-memory" and not owner_id:
            raise ValueError("Project knowledge requires its owner.")
        if category == "global-memory" and (owner_id or project_id or repository_id):
            raise ValueError("Global memory cannot name a developer or a repository.")
        if category == "global-memory" and source_path:
            raise ValueError("Global memory cannot contain private source paths.")
        metadata = {"category": category, "record_type": record_type}
        for key, value in (
            ("owner_id", owner_id),
            ("project_id", project_id),
            ("source_path", source_path),
            ("repository_id", repository_id),
            ("commit_id", commit_id),
            ("task_id", task_id),
        ):
            if value:
                metadata[key] = value
        return metadata
