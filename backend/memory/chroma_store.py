"""ChromaDB-backed long-term memory for AgentForge.

Persistent across docker-compose restarts (Group C) with a flush() escape
hatch exposed via POST /api/memory/flush. The embedding model is the
CPU-only sentence-transformers/all-MiniLM-L6-v2 so it never competes with
the active LLM for the RTX 2050's 4GB VRAM.

The ChromaDB import is deferred and the entire store gracefully degrades to
a no-op when `enable_chroma=False`, so the rest of the backend can call
remember()/recall() unconditionally.
"""

from __future__ import annotations

import asyncio
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.utils.logging_config import get_logger

log = get_logger(__name__)


class ChromaMemoryStore:
    """Thin async-friendly wrapper around a persistent Chroma collection.

    Chroma's Python client is synchronous, so all calls run in the default
    executor to avoid blocking the event loop. A single collection
    ('agentforge_memory') holds reasoning summaries, ADRs, and security
    findings -- queryable by agent_id, task_id, or free text.
    """

    COLLECTION = "agentforge_memory"
    EMBEDDING_MODEL = "sentence-transformers/all-MiniLM-L6-v2"

    def __init__(self, path: Path, enabled: bool = True) -> None:
        self._path = path
        self._enabled = enabled
        self._client: Any = None
        self._collection: Any = None
        self._lock = asyncio.Lock()
        self._init_error: str | None = None

    @property
    def enabled(self) -> bool:
        return self._enabled and self._init_error is None

    @property
    def init_error(self) -> str | None:
        return self._init_error

    async def initialise(self) -> None:
        """Create the persistent Chroma client and collection."""

        if not self._enabled:
            log.info("chroma_disabled")
            return

        def _init() -> tuple[Any, Any] | None:
            try:
                import chromadb
                from chromadb.config import Settings
                from chromadb.utils import embedding_functions
            except ImportError as exc:
                self._init_error = f"chromadb import failed: {exc}"
                return None

            try:
                self._path.mkdir(parents=True, exist_ok=True)
                client = chromadb.PersistentClient(
                    path=str(self._path),
                    settings=Settings(anonymized_telemetry=False, allow_reset=True),
                )
                embedding_fn = embedding_functions.SentenceTransformerEmbeddingFunction(
                    model_name=self.EMBEDDING_MODEL,
                )
                collection = client.get_or_create_collection(
                    name=self.COLLECTION,
                    embedding_function=embedding_fn,
                    metadata={"hnsw:space": "cosine"},
                )
            except (OSError, RuntimeError, ValueError) as exc:
                self._init_error = f"chroma init failed: {exc}"
                return None
            return client, collection

        result = await asyncio.to_thread(_init)
        if result is None:
            log.warning("chroma_init_failed", error=self._init_error)
            return
        self._client, self._collection = result
        log.info("chroma_initialised", path=str(self._path), model=self.EMBEDDING_MODEL)

    async def remember(
        self,
        *,
        doc_id: str,
        text: str,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        """Embed and upsert a single document. Returns False if disabled."""

        if not self.enabled or self._collection is None:
            return False
        meta = {"created_at": datetime.now(timezone.utc).isoformat(), **(metadata or {})}

        def _upsert() -> None:
            self._collection.upsert(ids=[doc_id], documents=[text], metadatas=[meta])

        async with self._lock:
            try:
                await asyncio.to_thread(_upsert)
            except (RuntimeError, ValueError) as exc:
                log.warning("chroma_upsert_failed", doc_id=doc_id, error=str(exc))
                return False
        return True

    async def recall(
        self,
        *,
        query: str,
        n_results: int = 4,
        where: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Semantic-search the collection. Returns [] when disabled."""

        if not self.enabled or self._collection is None:
            return []

        def _query() -> dict[str, Any]:
            return self._collection.query(
                query_texts=[query],
                n_results=n_results,
                where=where or None,
            )

        try:
            raw = await asyncio.to_thread(_query)
        except (RuntimeError, ValueError) as exc:
            log.warning("chroma_query_failed", error=str(exc))
            return []

        ids = (raw.get("ids") or [[]])[0]
        docs = (raw.get("documents") or [[]])[0]
        metas = (raw.get("metadatas") or [[]])[0]
        distances = (raw.get("distances") or [[]])[0]
        return [
            {"id": i, "document": d, "metadata": m, "distance": dist}
            for i, d, m, dist in zip(ids, docs, metas, distances, strict=False)
        ]

    async def flush(self) -> bool:
        """Wipe the collection. Backs POST /api/memory/flush.

        Implementation: drop and recreate the collection in place. Faster
        than deleting the on-disk Chroma directory and avoids reloading
        the embedding model.
        """

        if not self._enabled:
            return False

        def _flush() -> bool:
            if self._client is None:
                return False
            try:
                self._client.delete_collection(self.COLLECTION)
                from chromadb.utils import embedding_functions

                embedding_fn = embedding_functions.SentenceTransformerEmbeddingFunction(
                    model_name=self.EMBEDDING_MODEL,
                )
                self._collection = self._client.get_or_create_collection(
                    name=self.COLLECTION,
                    embedding_function=embedding_fn,
                    metadata={"hnsw:space": "cosine"},
                )
            except (RuntimeError, ValueError) as exc:
                log.warning("chroma_flush_failed", error=str(exc))
                return False
            return True

        async with self._lock:
            ok = await asyncio.to_thread(_flush)
            if ok:
                log.info("chroma_flushed")
            return ok

    async def hard_reset(self) -> bool:
        """Nuclear option: delete the on-disk Chroma directory and reinit."""

        if not self._enabled:
            return False

        def _reset() -> bool:
            try:
                shutil.rmtree(self._path, ignore_errors=True)
            except OSError as exc:
                log.warning("chroma_hard_reset_failed", error=str(exc))
                return False
            return True

        async with self._lock:
            ok = await asyncio.to_thread(_reset)
        if ok:
            self._client = None
            self._collection = None
            await self.initialise()
        return ok
