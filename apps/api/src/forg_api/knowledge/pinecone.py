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
CONTENT_FIELD = "content"
EMBEDDING_MODEL = "text-embedding-3-small"
EMBEDDING_DIMENSION = 1536
EMBEDDING_PROCESSING_LOCATION = "global"
DOCUMENTS_PER_UPSERT = 96
DOCUMENT_IDS_PER_DELETE = 500


class PineconeUnavailable(RuntimeError):
    """Pinecone is not configured or is unavailable."""


class IncompatibleIndex(RuntimeError):
    """The configured index exists but does not match FORG's schema."""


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

    def namespace_for(self, category: KnowledgeCategory) -> str:
        """Return the isolated Documents API namespace for a logical category."""
        if category not in KNOWLEDGE_CATEGORIES:
            raise ValueError("Unknown knowledge category.")
        return category

    def upsert_project_documents(
        self,
        category: ProjectContentCategory,
        documents: list[dict[str, Any]],
    ) -> None:
        """Write project content using the schema-based Documents API."""
        if category not in ("project-code", "project-docs"):
            raise ValueError("Repository indexing may only write project content.")
        if not documents:
            return
        index = self._get_client().index(self.settings.pinecone_index_name)
        namespace = self.namespace_for(category)
        for start in range(0, len(documents), DOCUMENTS_PER_UPSERT):
            index.documents.upsert(
                namespace=namespace,
                documents=documents[start : start + DOCUMENTS_PER_UPSERT],
            )

    def delete_project_documents(
        self, category: ProjectContentCategory, document_ids: list[str]
    ) -> None:
        """Delete only known document IDs from the matching project-content namespace."""
        if category not in ("project-code", "project-docs"):
            raise ValueError("Repository indexing may only delete project content.")
        if not document_ids:
            return
        index = self._get_client().index(self.settings.pinecone_index_name)
        namespace = self.namespace_for(category)
        for start in range(0, len(document_ids), DOCUMENT_IDS_PER_DELETE):
            index.documents.delete(
                namespace=namespace,
                ids=document_ids[start : start + DOCUMENT_IDS_PER_DELETE],
            )

    def search_project_documents(
        self,
        category: ProjectContentCategory,
        *,
        query: str,
        project_id: str,
        repository_id: str,
        top_k: int,
        timeout: float = 8.0,
    ) -> Any:
        """Search one project-content namespace with both identity filters enforced."""
        if category not in ("project-code", "project-docs"):
            raise ValueError("Repository retrieval may only search project content.")
        if not project_id or not repository_id or not query.strip():
            raise ValueError("Repository search requires identity and query text.")
        index = self._get_client().index(self.settings.pinecone_index_name)
        return index.documents.search(
            namespace=self.namespace_for(category),
            score_by=[{"type": "embed", "field": CONTENT_FIELD, "query": query}],
            top_k=top_k,
            filter={
                "$and": [
                    {"project_id": {"$eq": project_id}},
                    {"repository_id": {"$eq": repository_id}},
                ]
            },
            include_fields=[
                CONTENT_FIELD,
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
        if category == "global-memory" and source_path:
            raise ValueError("Global memory cannot contain private source paths.")
        metadata = {"category": category, "record_type": record_type}
        for key, value in (
            ("project_id", project_id),
            ("source_path", source_path),
            ("repository_id", repository_id),
            ("commit_id", commit_id),
            ("task_id", task_id),
        ):
            if value:
                metadata[key] = value
        return metadata
