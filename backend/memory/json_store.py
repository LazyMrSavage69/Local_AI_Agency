"""Persistent JSON task log.

Single append-only file mounted via docker-compose volume so task history
survives `docker-compose down`. Writes are serialised through an
asyncio.Lock to keep concurrent supervisor commits and approval updates from
shredding the file. Reads return the in-memory mirror so the Task Queue
panel can render the full history on dashboard load.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from backend.utils.logging_config import get_logger

log = get_logger(__name__)


TaskStatus = Literal[
    "pending",
    "running",
    "needs_approval",
    "approved",
    "rejected",
    "completed",
    "failed",
    "cancelled",
]


class TaskRecord(BaseModel):
    """One row in the persistent task log."""

    task_id: str
    project: str = "default"
    description: str
    status: TaskStatus = "pending"
    pipeline: list[str] = Field(default_factory=list)
    current_agent: str | None = None
    outputs: list[dict[str, Any]] = Field(default_factory=list)
    rejection_reason: str | None = None
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    updated_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class JSONTaskStore:
    """File-backed task store.

    The file format is a JSON array of TaskRecord objects. We write the
    whole array atomically via tempfile+os.replace on every change -- the
    log is small enough (hundreds of records, sub-megabyte) that this is
    far simpler than appending JSONL and cheaper than a real database.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = asyncio.Lock()
        self._records: dict[str, TaskRecord] = {}
        self._loaded = False

    @property
    def path(self) -> Path:
        return self._path

    async def load(self) -> None:
        """Read the file from disk into memory. Idempotent."""

        async with self._lock:
            if self._loaded:
                return
            self._path.parent.mkdir(parents=True, exist_ok=True)
            if not self._path.exists():
                self._records = {}
                self._loaded = True
                log.info("task_log_initialised", path=str(self._path))
                return
            try:
                raw = self._path.read_text(encoding="utf-8") or "[]"
                data = json.loads(raw)
            except (OSError, json.JSONDecodeError) as exc:
                log.error("task_log_load_failed", path=str(self._path), error=str(exc))
                # Don't blow up the backend -- start empty and let the user
                # inspect the corrupt file manually.
                self._records = {}
                self._loaded = True
                return
            self._records = {
                rec["task_id"]: TaskRecord.model_validate(rec)
                for rec in data
                if isinstance(rec, dict) and "task_id" in rec
            }
            self._loaded = True
            log.info("task_log_loaded", count=len(self._records), path=str(self._path))

    async def upsert(self, record: TaskRecord) -> TaskRecord:
        """Insert or replace a record and flush to disk."""

        async with self._lock:
            record.updated_at = datetime.now(timezone.utc).isoformat()
            self._records[record.task_id] = record
            await self._flush_locked()
            return record

    async def patch(self, task_id: str, **fields: Any) -> TaskRecord | None:
        """Apply a partial update to an existing record."""

        async with self._lock:
            current = self._records.get(task_id)
            if current is None:
                return None
            updated = current.model_copy(update={**fields, "updated_at": datetime.now(timezone.utc).isoformat()})
            self._records[task_id] = updated
            await self._flush_locked()
            return updated

    async def get(self, task_id: str) -> TaskRecord | None:
        async with self._lock:
            return self._records.get(task_id)

    async def list_all(self) -> list[TaskRecord]:
        async with self._lock:
            return sorted(self._records.values(), key=lambda r: r.created_at, reverse=True)

    async def _flush_locked(self) -> None:
        """Write the in-memory state to disk atomically. Lock must be held."""

        payload = json.dumps(
            [rec.model_dump() for rec in self._records.values()],
            indent=2,
            ensure_ascii=False,
        )
        directory = self._path.parent
        directory.mkdir(parents=True, exist_ok=True)
        # NamedTemporaryFile + os.replace gives atomic-on-POSIX, near-atomic
        # on Windows (no torn writes on crash).
        fd, tmp = tempfile.mkstemp(prefix=".task_log_", suffix=".tmp", dir=str(directory))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
            os.replace(tmp, self._path)
        except OSError as exc:
            log.error("task_log_flush_failed", error=str(exc), path=str(self._path))
            # Clean up the temp file if replace failed.
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
