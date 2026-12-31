from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from forg_api.core.config import Settings
from forg_api.knowledge.pinecone import (
    IncompatibleIndex,
    PineconeKnowledge,
    _schema,
)
from forg_api.main import app


def settings(**overrides: object) -> Settings:
    return Settings(_env_file=None, **overrides)


class FakeIndexes:
    def __init__(self, exists: bool = False, schema: dict | None = None) -> None:
        self.present = exists
        self.schema = schema
        self.created: list[dict] = []

    def exists(self, name: str) -> bool:
        return self.present

    def describe(self, name: str) -> object:
        return SimpleNamespace(schema=self.schema)

    def create(self, **kwargs: object) -> None:
        self.created.append(kwargs)
        self.present = True


class FakeClient:
    def __init__(self, indexes: FakeIndexes) -> None:
        self.indexes = indexes


def configured(**overrides: object) -> Settings:
    values = {
        "pinecone_enabled": True,
        "pinecone_api_key": "test-key",
        "pinecone_cloud": "aws",
        "pinecone_region": "us-east-1",
        **overrides,
    }
    return settings(**values)


def test_pinecone_defaults_and_secret_redaction() -> None:
    value = settings(pinecone_api_key="private-value")
    assert value.pinecone_enabled is False
    assert value.pinecone_index_name == "forg-knowledge"
    assert "private-value" not in repr(value)
    assert "private-value" not in value.model_dump_json()


def test_disabled_status_does_not_connect() -> None:
    client = FakeClient(FakeIndexes())
    service = PineconeKnowledge(settings(), client)
    status = service.status()
    assert status.enabled is False
    assert status.connected is False
    assert status.index_exists is None


def test_missing_credentials_are_safe() -> None:
    status = PineconeKnowledge(settings(pinecone_enabled=True)).status()
    assert status.configured is False
    assert "credentials" in status.message


def test_provision_creates_expected_documents_schema() -> None:
    indexes = FakeIndexes()
    PineconeKnowledge(configured(), FakeClient(indexes)).provision()
    assert len(indexes.created) == 1
    request = indexes.created[0]
    assert request["schema"] == _schema()
    content_field = request["schema"]["fields"]["content"]
    assert content_field["full_text_search"] == {"language": "en"}
    assert content_field["embed"] == {
        "model": "text-embedding-3-small",
        "dimension": 1536,
        "processing_location": "global",
        "write_parameters": {"truncate": "END"},
        "read_parameters": {"truncate": "END"},
    }
    assert request["deployment"] == {
        "deployment_type": "managed",
        "cloud": "aws",
        "region": "us-east-1",
    }
    assert request["read_capacity"] == {"mode": "OnDemand"}


def test_existing_compatible_index_is_reused_without_create() -> None:
    indexes = FakeIndexes(exists=True, schema=_schema())
    PineconeKnowledge(configured(), FakeClient(indexes)).provision()
    assert indexes.created == []


def test_existing_incompatible_index_fails_without_mutation() -> None:
    indexes = FakeIndexes(exists=True, schema={"fields": {}})
    with pytest.raises(IncompatibleIndex):
        PineconeKnowledge(configured(), FakeClient(indexes)).provision()
    assert indexes.created == []


def test_missing_cloud_or_region_prevents_creation() -> None:
    indexes = FakeIndexes()
    with pytest.raises(Exception, match="PINECONE_CLOUD"):
        PineconeKnowledge(
            configured(pinecone_region=None), FakeClient(indexes)
        ).provision()
    assert indexes.created == []


def test_status_does_not_leak_provider_exception() -> None:
    class BrokenIndexes:
        def exists(self, name: str) -> bool:
            raise RuntimeError("credential=test-secret")

    status = PineconeKnowledge(
        configured(), FakeClient(BrokenIndexes())  # type: ignore[arg-type]
    ).status()
    assert status.connected is False
    assert "test-secret" not in status.model_dump_json()


def test_category_metadata_isolated_and_global_source_blocked() -> None:
    service = PineconeKnowledge(settings())
    assert service.namespace_for("project-code", "ada") == "project-code--ada"
    assert service.namespace_for("project-docs", "ada") == "project-docs--ada"
    assert service.namespace_for("project-memory", "ada") == "project-memory--ada"
    assert service.namespace_for("global-memory") == "global-memory"
    metadata = service.validate_metadata(
        "project-code",
        owner_id="ada",
        project_id="project-1",
        record_type="source-file",
        source_path="src/main.py",
        repository_id="repo-1",
        commit_id="abc123",
        task_id="task-1",
    )
    assert metadata["category"] == "project-code"
    assert (metadata["owner_id"], metadata["project_id"]) == ("ada", "project-1")
    assert metadata["source_path"] == "src/main.py"
    assert metadata["task_id"] == "task-1"
    with pytest.raises(ValueError, match="private source"):
        service.validate_metadata(
            "global-memory",
            record_type="note",
            source_path="src/private.py",
        )
    with pytest.raises(ValueError, match="project_id"):
        service.validate_metadata("project-docs", record_type="document")
    with pytest.raises(ValueError, match="owner"):
        service.validate_metadata("project-docs", project_id="p", record_type="document")
    with pytest.raises(ValueError, match="cannot name"):
        service.validate_metadata("global-memory", owner_id="ada", record_type="note")


def test_status_endpoints_are_safe_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "forg_api.api.v1.routes.knowledge.get_settings", lambda: settings()
    )
    with TestClient(app) as client:
        connection = client.get("/api/v1/knowledge/connection-status")
        index = client.get("/api/v1/knowledge/index-status")
    assert connection.status_code == 200
    assert index.status_code == 200
    assert connection.json()["enabled"] is False
    assert index.json()["index_name"] == "forg-knowledge"
