"""ChromaDB implementation of SemanticIndexRepository."""

from __future__ import annotations

from pathlib import Path
import threading
import time
from typing import Any, Optional
from uuid import UUID

from contracts.base import MemoryStatus, Result, Scope
from contracts.memory import Memory
from database.repositories import SemanticIndexRepository

try:
    import chromadb

    CHROMADB_AVAILABLE = True
except ImportError:
    chromadb = None
    CHROMADB_AVAILABLE = False


class SQLiteSemanticIndexRepository(SemanticIndexRepository):
    """ChromaDB-backed derived index for canonical SQLite memories."""

    COLLECTION_NAME = "memories"
    IDENTITY_KEYS = ("recall_embedding_provider", "recall_embedding_model")
    CHUNK_SEPARATOR = "::chunk::"
    CHUNK_CHAR_THRESHOLD = 750
    CHUNK_MAX_CHARS = 700
    CHUNK_OVERLAP_CHARS = 120

    def __init__(
        self,
        conn,
        persist_directory: str | Path | None = None,
        embedding_function: Any = None,
        embedding_provider: str | None = None,
        embedding_model: str | None = None,
    ) -> None:
        # Keep the SQLite connection for compatibility with the repository contract.
        self._conn = conn
        self._persist_directory = Path(
            persist_directory or Path.home() / ".recall" / "chroma"
        )
        self._embedding_function = embedding_function
        self._embedding_provider = embedding_provider
        self._embedding_model = embedding_model
        self._client: Optional[Any] = None
        self._memory_collection: Optional[Any] = None
        self._initialized = False
        self._init_error: Optional[str] = None
        self._permanent_init_error = False
        self._identity_mismatch = False
        self._lock = threading.RLock()

    def _initialize(self) -> None:
        with self._lock:
            if self._initialized or self._permanent_init_error:
                return
            self._init_error = None
            if not CHROMADB_AVAILABLE:
                self._init_error = (
                    "ChromaDB is unavailable. Install RECALL's semantic extra with "
                    "`python -m pip install -e '.[semantic]'`."
                )
                self._permanent_init_error = True
                return
            if (
                self._embedding_function is None
                or not self._embedding_provider
                or not self._embedding_model
            ):
                self._init_error = (
                    "Semantic embedding is not configured. Use the Core composition "
                    "factory or inject an embedding function with provider and model identity."
                )
                self._permanent_init_error = True
                return

            last_exc: Optional[Exception] = None
            for attempt in range(3):
                try:
                    self._persist_directory.mkdir(parents=True, exist_ok=True)
                    self._client = chromadb.PersistentClient(
                        path=str(self._persist_directory)
                    )
                    existing = {
                        getattr(collection, "name", collection)
                        for collection in self._client.list_collections()
                    }
                    if self.COLLECTION_NAME in existing:
                        self._memory_collection = self._client.get_collection(
                            name=self.COLLECTION_NAME,
                            embedding_function=None,
                        )
                    else:
                        self._memory_collection = self._client.create_collection(
                            name=self.COLLECTION_NAME,
                            metadata=self._expected_metadata(),
                            embedding_function=self._embedding_function,
                        )
                    actual_metadata = self._memory_collection.metadata or {}
                    expected_metadata = self._expected_metadata()
                    mismatches = {
                        key: (actual_metadata.get(key), expected_metadata[key])
                        for key in self.IDENTITY_KEYS
                        if actual_metadata.get(key) != expected_metadata[key]
                    }
                    if actual_metadata.get("hnsw:space") != "cosine":
                        mismatches["hnsw:space"] = (
                            actual_metadata.get("hnsw:space"),
                            "cosine",
                        )
                    self._initialized = True
                    if mismatches:
                        self._identity_mismatch = True
                        self._permanent_init_error = True
                        self._init_error = (
                            "Chroma memory collection embedding identity does not match "
                            f"the configured provider/model: {mismatches}. Run the explicit "
                            "semantic-index rebuild to re-embed canonical SQLite memories."
                        )
                    else:
                        self._memory_collection = self._client.get_collection(
                            name=self.COLLECTION_NAME,
                            embedding_function=self._embedding_function,
                        )
                    return
                except Exception as exc:
                    last_exc = exc
                    close = getattr(self._client, "close", None)
                    if callable(close):
                        try:
                            close()
                        except Exception:
                            pass
                    self._client = None
                    self._memory_collection = None
                    self._initialized = False
                    if attempt < 2:
                        time.sleep(0.15 * (attempt + 1))

            self._init_error = f"Failed to initialize ChromaDB: {last_exc}"

    def _check_initialized(self) -> Optional[Result[Any]]:
        with self._lock:
            if not self._initialized:
                self._initialize()
            if self._init_error:
                return Result.err(self._init_error)
            return None

    def _expected_metadata(self) -> dict[str, str]:
        return {
            "hnsw:space": "cosine",
            "recall_embedding_provider": self._embedding_provider or "",
            "recall_embedding_model": self._embedding_model or "",
        }

    @staticmethod
    def _memory_metadata(memory: Memory) -> dict[str, str]:
        return {
            "canonical_id": str(memory.id),
            "record_type": "memory",
            "project_id": str(memory.project_id) if memory.project_id else "__global__",
            "session_id": str(memory.session_id) if memory.session_id else "__none__",
            "scope": (
                memory.scope.value
                if isinstance(memory.scope, Scope)
                else str(memory.scope)
            ),
            "memory_type": memory.memory_type,
            "status": (
                memory.status.value
                if isinstance(memory.status, MemoryStatus)
                else str(memory.status)
            ),
        }

    @classmethod
    def _split_content_into_chunks(cls, memory: Memory) -> list[str]:
        content = memory.content or ""
        if (
            memory.memory_type != "compaction_summary"
            and len(content) <= cls.CHUNK_CHAR_THRESHOLD
        ):
            return [content]

        if memory.memory_type == "compaction_summary":
            # Split compaction summaries along entry blocks ([uuid] ...) so each
            # compacted entry remains semantically searchable inside MiniLM's window.
            lines = [line for line in content.splitlines() if line.strip()]
            chunks: list[str] = []
            current: list[str] = []
            current_len = 0
            for line in lines:
                if line.startswith("[Compacted v") and not current:
                    continue
                if current and current_len + len(line) + 1 > cls.CHUNK_MAX_CHARS:
                    chunks.append("\n".join(current))
                    current = []
                    current_len = 0
                if len(line) > cls.CHUNK_MAX_CHARS:
                    if current:
                        chunks.append("\n".join(current))
                        current = []
                        current_len = 0
                    chunks.extend(cls._window_text(line))
                else:
                    current.append(line)
                    current_len += len(line) + 1
            if current:
                chunks.append("\n".join(current))
            return chunks or [content]

        return cls._window_text(content)

    @classmethod
    def _window_text(cls, text: str) -> list[str]:
        if len(text) <= cls.CHUNK_MAX_CHARS:
            return [text]
        chunks: list[str] = []
        step = max(1, cls.CHUNK_MAX_CHARS - cls.CHUNK_OVERLAP_CHARS)
        start = 0
        while start < len(text):
            chunk = text[start : start + cls.CHUNK_MAX_CHARS]
            chunks.append(chunk)
            if start + cls.CHUNK_MAX_CHARS >= len(text):
                break
            start += step
        return chunks

    def _delete_canonical_ids(self, memory_ids: list[UUID]) -> None:
        if not memory_ids or self._memory_collection is None:
            return
        targets = {str(mid) for mid in memory_ids}
        if len(targets) == 1:
            single_id = next(iter(targets))
            try:
                self._memory_collection.delete(where={"canonical_id": single_id})
                return
            except TypeError:
                pass
        else:
            try:
                self._memory_collection.delete(where={"canonical_id": {"$in": list(targets)}})
                return
            except (TypeError, ValueError):
                pass
        prefixes = tuple(f"{mid}{self.CHUNK_SEPARATOR}" for mid in targets)
        try:
            existing_ids = self._memory_collection.get(include=[]).get("ids", [])
        except TypeError:
            existing_ids = self._memory_collection.get().get("ids", [])
        except Exception:
            existing_ids = []
        to_delete = [
            rec_id
            for rec_id in existing_ids
            if rec_id in targets or rec_id.startswith(prefixes)
        ]
        if not to_delete:
            to_delete = list(targets)
        self._memory_collection.delete(ids=to_delete)

    def _upsert_memories(self, memories: list[Memory]) -> None:
        if not memories:
            return
        ids: list[str] = []
        documents: list[str] = []
        metadatas: list[dict[str, str]] = []
        self._delete_canonical_ids([memory.id for memory in memories])
        for memory in memories:
            base_meta = self._memory_metadata(memory)
            chunks = self._split_content_into_chunks(memory)
            for idx, chunk in enumerate(chunks):
                rec_id = (
                    str(memory.id)
                    if idx == 0
                    else f"{memory.id}{self.CHUNK_SEPARATOR}{idx}"
                )
                ids.append(rec_id)
                documents.append(chunk)
                metadatas.append(base_meta)
        self._memory_collection.upsert(
            ids=ids,
            documents=documents,
            metadatas=metadatas,
        )

    def index_memory(self, memory: Memory) -> Result[bool]:
        error = self._check_initialized()
        if error:
            return error
        try:
            if memory.status != MemoryStatus.ACTIVE:
                self._delete_canonical_ids([memory.id])
                return Result.ok(True)
            self._upsert_memories([memory])
            return Result.ok(True)
        except Exception as exc:
            return Result.err(f"Failed to index memory {memory.id}: {exc}")

    def update_memory(self, memory: Memory) -> Result[bool]:
        return self.index_memory(memory)

    def remove_memory(self, memory_id: UUID) -> Result[bool]:
        error = self._check_initialized()
        if error:
            return error
        try:
            self._delete_canonical_ids([memory_id])
            return Result.ok(True)
        except Exception as exc:
            return Result.err(f"Failed to remove memory {memory_id}: {exc}")

    def remove_by_project(self, project_id: UUID) -> Result[bool]:
        error = self._check_initialized()
        if error:
            return error
        try:
            self._memory_collection.delete(where={"project_id": str(project_id)})
            return Result.ok(True)
        except Exception as exc:
            return Result.err(f"Failed to remove memories for project {project_id}: {exc}")

    def search_similar(
        self,
        query: str,
        project_id: Optional[UUID],
        limit: int,
    ) -> Result[list[tuple[UUID, float]]]:
        if limit <= 0 or not query.strip():
            return Result.ok([])
        error = self._check_initialized()
        if error:
            return error

        try:
            where: dict[str, Any] = {"status": MemoryStatus.ACTIVE.value}
            if project_id is not None:
                where = {
                    "$and": [
                        where,
                        {
                            "$or": [
                                {"project_id": str(project_id)},
                                {
                                    "$and": [
                                        {"scope": Scope.GLOBAL.value},
                                        {"project_id": "__global__"},
                                    ]
                                },
                            ]
                        },
                    ]
                }
            query_limit = max(limit * 3, limit)
            try:
                total_count = int(self._memory_collection.count())
                if total_count > 0:
                    query_limit = min(query_limit, total_count)
            except Exception:
                pass

            results = self._memory_collection.query(
                query_texts=[query],
                n_results=max(1, query_limit),
                where=where,
                include=["distances"],
            )
            ids = results.get("ids", [[]])[0]
            distances = results.get("distances", [[]])[0]
            best_by_canonical: dict[UUID, float] = {}
            for raw_id, distance in zip(ids, distances):
                canonical_str = str(raw_id).split(self.CHUNK_SEPARATOR, 1)[0]
                canonical_uuid = UUID(canonical_str)
                score = 1.0 - float(distance)
                prev = best_by_canonical.get(canonical_uuid)
                if prev is None or score > prev:
                    best_by_canonical[canonical_uuid] = score
            ranked_hits = sorted(
                best_by_canonical.items(), key=lambda item: item[1], reverse=True
            )[:limit]
            return Result.ok(ranked_hits)
        except Exception as exc:
            return Result.err(f"Failed to search similar memories: {exc}")

    def rebuild_from_canonical(self, memories: list[Memory]) -> Result[int]:
        try:
            if not self._initialized:
                self._initialize()
            if self._identity_mismatch:
                self._client.delete_collection(name=self.COLLECTION_NAME)
                self._memory_collection = self._client.create_collection(
                    name=self.COLLECTION_NAME,
                    metadata=self._expected_metadata(),
                    embedding_function=self._embedding_function,
                )
                self._identity_mismatch = False
                self._init_error = None
            elif self._init_error:
                return Result.err(self._init_error)

            existing_ids = self._memory_collection.get().get("ids", [])
            for start in range(0, len(existing_ids), 500):
                self._memory_collection.delete(ids=existing_ids[start : start + 500])

            active_memories = [
                memory for memory in memories if memory.status == MemoryStatus.ACTIVE
            ]
            for start in range(0, len(active_memories), 128):
                self._upsert_memories(active_memories[start : start + 128])
            return Result.ok(len(active_memories))
        except Exception as exc:
            return Result.err(f"Failed to rebuild semantic index: {exc}")

    def health_check(self) -> Result[dict[str, Any]]:
        with self._lock:
            if not CHROMADB_AVAILABLE:
                return Result.ok({
                    "status": "unavailable",
                    "reason": (
                        "ChromaDB is unavailable; install `.[semantic]` to enable "
                        "semantic retrieval."
                    ),
                })
            if not self._initialized:
                self._initialize()
            if self._init_error:
                return Result.ok({
                    "status": "error" if self._identity_mismatch else "unavailable",
                    "reason": self._init_error,
                })
            try:
                embeddings = self._embedding_function(
                    ["RECALL semantic index health check"]
                )
                if len(embeddings) != 1 or not embeddings[0]:
                    raise ValueError(
                        "The configured embedding function returned no vector"
                    )
                try:
                    raw_ids = self._memory_collection.get(include=[]).get("ids", [])
                except TypeError:
                    raw_ids = self._memory_collection.get().get("ids", [])
                canonical_count = len(
                    {str(rec_id).split(self.CHUNK_SEPARATOR, 1)[0] for rec_id in raw_ids}
                )
                return Result.ok({
                    "status": "healthy",
                    "memory_count": canonical_count,
                    "chunk_count": len(raw_ids),
                    "embedding_provider": self._embedding_provider,
                    "embedding_model": self._embedding_model,
                    "embedding_dimensions": len(embeddings[0]),
                })
            except Exception as exc:
                return Result.ok({"status": "error", "error": str(exc)})

    def warmup(self) -> Result[bool]:
        """Pre-initialize Chroma client, collection, and embedding function."""
        with self._lock:
            err = self._check_initialized()
            if err:
                return err
            if hasattr(self._embedding_function, "warmup"):
                try:
                    return self._embedding_function.warmup()
                except Exception as exc:
                    return Result.err(f"Embedding warmup failed: {exc}")
            return Result.ok(True)

    def close(self) -> None:
        """Release the Chroma client when its implementation exposes close()."""
        with self._lock:
            close = getattr(self._client, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
            self._memory_collection = None
            self._client = None
            self._initialized = False
            self._init_error = None
            self._permanent_init_error = False
            self._identity_mismatch = False
