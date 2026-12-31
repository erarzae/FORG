from datetime import datetime, timezone
import hashlib
import re
from threading import Event, Thread
from typing import Any, Literal

from pydantic import BaseModel

from forg_api.knowledge.pinecone import PineconeKnowledge, project_identity
from forg_api.repository_inspection.models import RepositoryInspection
from forg_api.repository_inspection.service import (
    MAX_CONTEXT_FILES,
    MAX_FILE_BYTES,
    MAX_TOTAL_SOURCE_BYTES,
    redact_source,
)
from forg_api.repository_inspection.workspace import ReadOnlyWorkspace
from forg_api.repository_indexing.chunking import classify_path, chunk_text
from forg_api.storage.index_repository import (
    IndexCandidate,
    IndexRunState,
    IndexedFileState,
    RepositoryIndexRepository,
)


class RepositoryIndexStatus(BaseModel):
    task_id: str
    project_id: str
    repository_id: str
    status: Literal["running", "partial", "complete", "failed"]
    completion_state: Literal["partial", "complete", "failed"]
    discovered_files: int
    eligible_files: int
    indexed_files: int
    skipped_files: int
    deferred_files: int
    updated_files: int
    deleted_files: int
    failed_files: int
    chunk_counts: dict[str, int]
    error: str | None
    started_at: datetime
    updated_at: datetime

    @classmethod
    def from_state(cls, state: IndexRunState) -> "RepositoryIndexStatus":
        if state.status == "running":
            public_status: Literal["running", "partial", "complete", "failed"] = "running"
        elif state.status == "failed":
            public_status = "failed"
        else:
            public_status = (
                "complete" if state.completion_state == "complete" else "partial"
            )
        return cls(
            task_id=state.task_id,
            project_id=state.project_id,
            repository_id=state.repository_id,
            status=public_status,
            completion_state=state.completion_state,  # type: ignore[arg-type]
            discovered_files=state.discovered_files,
            eligible_files=state.eligible_files,
            indexed_files=state.indexed_files,
            skipped_files=state.skipped_files,
            deferred_files=state.deferred_files,
            updated_files=state.updated_files,
            deleted_files=state.deleted_files,
            failed_files=state.failed_files,
            chunk_counts={
                "project-code": state.project_code_chunks,
                "project-docs": state.project_docs_chunks,
            },
            error=state.error,
            started_at=state.started_at,
            updated_at=state.updated_at,
        )


class RepositoryIndexingService:
    """Bounded, resumable repository to Pinecone Documents API pipeline."""

    LEASE_HEARTBEAT_INTERVAL = 5

    def __init__(
        self,
        workspace: ReadOnlyWorkspace,
        pinecone: PineconeKnowledge,
        state: RepositoryIndexRepository,
        *,
        owner_id: str,
    ) -> None:
        # From FORG's record of the task, never from a request.
        self.owner_id = owner_id
        self.workspace = workspace
        self.pinecone = pinecone
        self.state = state
        self._lease_tokens: dict[str, str] = {}
        self._lease_stops: dict[str, Event] = {}

    @property
    def repository_id(self) -> str:
        return self.workspace.repository_id

    @property
    def project_id(self) -> str:
        return project_identity(self.owner_id, self.repository_id)

    def _discover(self) -> tuple[list[IndexCandidate], int, bool, int, int]:
        paths = sorted(set(self.workspace.iter_files()), key=str.casefold)
        scan_complete = not bool(
            getattr(self.workspace, "enumeration_truncated", False)
        )
        existing = {
            (item.category, item.source_path)
            for item in self.state.list_files(self.project_id, self.repository_id)
        }
        candidates: list[IndexCandidate] = []
        discovered = 0
        failed = 0
        skipped = 0
        for path in paths:
            classification = classify_path(path)
            if classification is None:
                continue
            discovered += 1
            try:
                source = self.workspace.read_text(path, MAX_FILE_BYTES)
                if source is None:
                    if (classification[0], path) in existing:
                        failed += 1
                        scan_complete = False
                    else:
                        skipped += 1
                    continue
                safe_source = redact_source(source)
                if safe_source is None or not safe_source.strip() or not chunk_text(safe_source):
                    skipped += 1
                    continue
                category, language = classification
                candidates.append(
                    IndexCandidate(
                        source_path=path,
                        category=category,
                        language=language,
                        content_hash=hashlib.sha256(
                            source.encode("utf-8")
                        ).hexdigest(),
                        byte_size=len(source.encode("utf-8")),
                    )
                )
            except Exception:
                failed += 1
                scan_complete = False
        if not scan_complete and failed == 0:
            failed = 1
        return candidates, discovered, scan_complete, failed, skipped

    def start(self, task_id: str) -> bool:
        candidates, discovered, scan_complete, failed, skipped = self._discover()
        started = self.state.start_run(
            task_id,
            self.project_id,
            self.repository_id,
            candidates,
            scan_complete=scan_complete,
            scan_failed_files=failed,
            scan_skipped_files=skipped,
            discovered_files=discovered,
        )
        if not started:
            return False
        token = self.state.get_lease_token(task_id)
        if token is None:
            return False
        self._lease_tokens[task_id] = token
        return True

    def get_status(self, task_id: str) -> RepositoryIndexStatus | None:
        run = self.state.get_run(task_id)
        return RepositoryIndexStatus.from_state(run) if run else None

    @staticmethod
    def _chunk_id(
        project_id: str, repository_id: str, category: str, path: str, number: int
    ) -> str:
        value = "\0".join((project_id, repository_id, category, path, str(number)))
        return "forg-" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:40]

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    def run(self, task_id: str, inspection: RepositoryInspection) -> None:
        token = self._lease_tokens.get(task_id)
        stop = Event()
        self._lease_stops[task_id] = stop

        def keep_lease() -> None:
            while not stop.wait(self.LEASE_HEARTBEAT_INTERVAL):
                if token is None or not self.state.renew_lease(task_id, token):
                    stop.set()

        Thread(target=keep_lease, daemon=True).start()
        try:
            self._run_batch(task_id, inspection)
        finally:
            stop = self._lease_stops.pop(task_id, None)
            if stop is not None:
                stop.set()
            self._lease_tokens.pop(task_id, None)

    def _assert_lease(self, task_id: str) -> None:
        token = self._lease_tokens.get(task_id)
        if token is None or not self.state.owns_lease(task_id, token):
            raise RuntimeError("Repository indexing lease was lost.")

    def _run_batch(self, task_id: str, inspection: RepositoryInspection) -> None:
        try:
            if not self._valid_repository_identity(inspection):
                self._mark_pending_failed(task_id)
                self.state.finish_batch(
                    task_id,
                    lease_token=self._lease_tokens[task_id],
                    completion_state="failed",
                    error="The saved inspection does not match the configured repository.",
                )
                return
            self._assert_lease(task_id)
            pinecone_status = self.pinecone.status()
            if not (pinecone_status.connected and pinecone_status.compatible):
                self._mark_pending_failed(task_id)
                self.state.finish_batch(
                    task_id,
                    lease_token=self._lease_tokens[task_id],
                    completion_state="failed",
                    error="Pinecone is disabled, unavailable, or incompatible.",
                )
                return

            queue = self.state.list_queue(task_id, state="pending")
            selected: list[IndexCandidate] = []
            selected_bytes = 0
            for candidate in queue:
                if len(selected) >= MAX_CONTEXT_FILES:
                    continue
                # A file over the batch limit is still under MAX_FILE_BYTES; it gets a
                # batch of its own.
                if (
                    selected
                    and selected_bytes + candidate.byte_size > MAX_TOTAL_SOURCE_BYTES
                ):
                    continue
                selected.append(candidate)
                selected_bytes += candidate.byte_size

            used_bytes = 0
            for candidate in selected:
                try:
                    self._assert_lease(task_id)
                    source = self.workspace.read_text(
                        candidate.source_path, MAX_FILE_BYTES
                    )
                    if source is None:
                        self._set_queue_state(task_id, candidate, "failed")
                        continue
                    raw_hash = hashlib.sha256(source.encode("utf-8")).hexdigest()
                    byte_size = len(source.encode("utf-8"))
                    if raw_hash != candidate.content_hash:
                        if getattr(self.workspace, "immutable", False):
                            # A snapshot file changed after it was verified.
                            self._set_queue_state(task_id, candidate, "failed")
                            continue
                        candidate = candidate.model_copy(
                            update={"content_hash": raw_hash, "byte_size": byte_size}
                        )
                        token = self._lease_tokens[task_id]
                        if not self.state.update_candidate_owned(
                            task_id, token, candidate
                        ):
                            raise RuntimeError("Repository indexing lease was lost.")
                    if used_bytes and used_bytes + byte_size > MAX_TOTAL_SOURCE_BYTES:
                        continue
                    used_bytes += byte_size

                    safe_source = redact_source(source)
                    old = next(
                        (
                            state
                            for state in self.state.list_files(
                                self.project_id, self.repository_id
                            )
                            if state.category == candidate.category
                            and state.source_path == candidate.source_path
                        ),
                        None,
                    )
                    if old is not None and old.content_hash == raw_hash:
                        self._set_queue_state(task_id, candidate, "skipped")
                        continue
                    if safe_source is None or not safe_source.strip():
                        self._delete_old_file(candidate.category, old)
                        self._set_queue_state(task_id, candidate, "skipped")
                        continue
                    chunks = chunk_text(safe_source)
                    if not chunks:
                        self._delete_old_file(candidate.category, old)
                        self._set_queue_state(task_id, candidate, "skipped")
                        continue

                    indexed_at = self._now()
                    documents: list[dict[str, Any]] = []
                    new_ids: list[str] = []
                    for number, chunk in enumerate(chunks):
                        document_id = self._chunk_id(
                            self.project_id,
                            self.repository_id,
                            candidate.category,
                            candidate.source_path,
                            number,
                        )
                        metadata = self.pinecone.validate_metadata(
                            candidate.category,  # type: ignore[arg-type]
                            owner_id=self.owner_id,
                            project_id=self.project_id,
                            record_type=(
                                "source-code"
                                if candidate.category == "project-code"
                                else "documentation"
                            ),
                            source_path=candidate.source_path,
                            repository_id=self.repository_id,
                            task_id=task_id,
                        )
                        metadata.update(
                            {
                                "content_hash": raw_hash,
                                "language": candidate.language,
                                "start_line": chunk.start_line,
                                "end_line": chunk.end_line,
                                "indexed_at": indexed_at,
                            }
                        )
                        documents.append(
                            {"_id": document_id, "content": chunk.content, **metadata}
                        )
                        new_ids.append(document_id)

                    self.pinecone.upsert_project_documents(
                        candidate.category,  # type: ignore[arg-type]
                        documents,
                        owner_id=self.owner_id,
                    )
                    self._assert_lease(task_id)
                    stale_ids = (
                        [item for item in old.chunk_ids if item not in set(new_ids)]
                        if old is not None
                        else []
                    )
                    self.pinecone.delete_project_documents(
                        candidate.category,  # type: ignore[arg-type]
                        stale_ids,
                        owner_id=self.owner_id,
                    )
                    self._assert_lease(task_id)
                    token = self._lease_tokens[task_id]
                    saved = self.state.save_file_owned(
                        task_id,
                        token,
                        IndexedFileState(
                            project_id=self.project_id,
                            repository_id=self.repository_id,
                            category=candidate.category,
                            source_path=candidate.source_path,
                            content_hash=raw_hash,
                            language=candidate.language,
                            chunk_ids=new_ids,
                            indexed_at=indexed_at,
                        )
                    )
                    if not saved:
                        raise RuntimeError("Repository indexing lease was lost.")
                    self._set_queue_state(
                        task_id,
                        candidate,
                        "updated" if old is not None else "indexed",
                    )
                except Exception:
                    token = self._lease_tokens.get(task_id)
                    if token is not None and self.state.owns_lease(task_id, token):
                        self._set_queue_state(task_id, candidate, "failed")

            self._finish_operation(task_id)
        except Exception:
            token = self._lease_tokens.get(task_id)
            if token is not None and self.state.owns_lease(task_id, token):
                self._mark_pending_failed(task_id)
                self.state.finish_batch(
                    task_id,
                    lease_token=token,
                    completion_state="failed",
                    error="Indexing could not complete safely; retry after checking configuration.",
                )

    def _valid_repository_identity(self, inspection: RepositoryInspection) -> bool:
        configured_id = self.repository_id
        return bool(
            isinstance(configured_id, str)
            and re.fullmatch(r"[0-9a-f]{32}", configured_id)
            and isinstance(inspection.repository_id, str)
            and re.fullmatch(r"[0-9a-f]{32}", inspection.repository_id)
            and inspection.repository_id == configured_id
        )

    def _set_queue_state(
        self, task_id: str, candidate: IndexCandidate, state: str
    ) -> None:
        token = self._lease_tokens.get(task_id)
        if token is None or not self.state.set_queue_state_owned(
            task_id, token, candidate.source_path, candidate.category, state
        ):
            raise RuntimeError("Repository indexing lease was lost.")

    def _finish_operation(self, task_id: str) -> None:
        self._assert_lease(task_id)
        queue = self.state.list_queue(task_id)
        pending = [item for item in queue if item.state == "pending"]
        failed = [item for item in queue if item.state == "failed"]
        run = self.state.get_run(task_id)
        if run is None:
            return
        if pending:
            self.state.finish_batch(
                task_id,
                lease_token=self._lease_tokens[task_id],
                completion_state="partial",
                error="Indexing batch finished; deferred files remain for the next request.",
            )
            return
        if failed or run.failed_files > 0 or not run.scan_complete:
            self.state.finish_batch(
                task_id,
                lease_token=self._lease_tokens[task_id],
                completion_state="failed",
                error="Some files failed safety checks or indexing; retry after resolving them.",
            )
            return

        queue_keys = {(item.category, item.source_path) for item in queue}
        deleted = 0
        try:
            for old in self.state.list_files(self.project_id, self.repository_id):
                self._assert_lease(task_id)
                if (old.category, old.source_path) in queue_keys:
                    continue
                self._delete_old_file(old.category, old)
                deleted += 1
        except Exception:
            token = self._lease_tokens.get(task_id)
            if token is None or not self.state.owns_lease(task_id, token):
                return
            self.state.finish_batch(
                task_id,
                lease_token=token,
                completion_state="failed",
                error="Stale repository records could not be fully removed; retry is safe.",
                deleted_files=deleted,
            )
            return

        self.state.finish_batch(
            task_id,
            lease_token=self._lease_tokens[task_id],
            completion_state="complete",
            error=None,
            deleted_files=deleted,
            cleanup_complete=True,
        )

    def _delete_old_file(
        self, category: str, old: IndexedFileState | None
    ) -> None:
        if old is None:
            return
        self.pinecone.delete_project_documents(
            category,  # type: ignore[arg-type]
            old.chunk_ids,
            owner_id=self.owner_id,
        )
        self.state.delete_file(old)

    def _mark_pending_failed(self, task_id: str) -> None:
        token = self._lease_tokens.get(task_id)
        if token is None or not self.state.owns_lease(task_id, token):
            return
        for candidate in self.state.list_queue(task_id, state="pending"):
            self._set_queue_state(task_id, candidate, "failed")
