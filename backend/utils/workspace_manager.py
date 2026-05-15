"""Sandboxed workspace writer.

Every file an agent produces lands here. The manager enforces three things
that the rest of the backend depends on:

  1. Sandbox: writes can only target paths inside ``settings.workspace_root``
     (default ``./workspace/project``). Symlinks, ``..`` traversal, drive
     hops on Windows, and absolute paths outside the root are all rejected
     before any bytes hit disk.
  2. Pre-flight validation: ``.py`` files are parsed with :mod:`ast` and
     ``.json`` files with :func:`json.loads` *before* the write happens. A
     bad payload raises ``WorkspaceValidationError`` and the file is left
     untouched -- no half-written code reaches the disk.
  3. Visibility: every successful write, delete, or mkdir publishes a
     ``workspace_change`` :class:`AgentEvent` on the shared broker, plus
     a fresh ``workspace_tree`` snapshot so the dashboard's Workspace
     panel can re-render without polling.

The manager is intentionally stateless aside from the broker handle and
the resolved root. Two coroutines writing concurrently are serialised
through an :class:`asyncio.Lock` so the on-disk view and the broadcast
``workspace_tree`` payload stay consistent.
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from backend.config import AgentForgeSettings, get_settings
from backend.events import AgentEvent, EventBroker, get_event_broker
from backend.utils.logging_config import get_logger

log = get_logger(__name__)


class WorkspaceError(Exception):
    """Base class for workspace failures surfaced to agents."""


class WorkspaceSandboxError(WorkspaceError):
    """Path escaped the sandbox root."""


class WorkspaceValidationError(WorkspaceError):
    """Payload failed pre-write syntax/structure validation."""


@dataclass(slots=True)
class WriteResult:
    """Outcome of a single write operation, returned to the caller."""

    path: str
    bytes_written: int
    created: bool
    validated: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "bytes_written": self.bytes_written,
            "created": self.created,
            "validated": self.validated,
        }


class WorkspaceManager:
    """Sandbox + validator + event emitter for all agent file output.

    Lifecycle is process-wide: instantiate once via
    :func:`get_workspace_manager` and pass the same instance to any agent
    that needs to persist artifacts.
    """

    def __init__(
        self,
        *,
        broker: EventBroker | None = None,
        settings: AgentForgeSettings | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._broker = broker or get_event_broker()
        self._root = self._resolve_root(self._settings.workspace_root)
        self._lock = asyncio.Lock()
        self._root.mkdir(parents=True, exist_ok=True)
        log.info("workspace_manager_ready", root=str(self._root), dry_run=self._settings.dry_run)

    # ---- Public API --------------------------------------------------------

    @property
    def root(self) -> Path:
        return self._root

    async def write_file(
        self,
        relative_path: str | os.PathLike[str],
        content: str | bytes,
        *,
        agent_id: str | None = None,
        task_id: str | None = None,
        validate: bool = True,
    ) -> WriteResult:
        """Write a file inside the sandbox after validating its payload.

        ``validate`` defaults to True; pass False only for binary blobs the
        agent has explicitly opted out of syntax checking. Set
        ``settings.dry_run`` to skip the actual disk write -- the result
        still reports the intended action so the dashboard can show it.
        """

        target = self._safe_resolve(relative_path)
        text_payload, byte_payload = self._coerce_payload(content)
        validated = False
        if validate and text_payload is not None:
            self._validate_payload(target, text_payload)
            validated = True

        async with self._lock:
            existed = target.exists()
            if self._settings.dry_run:
                log.info(
                    "workspace_write_dry_run",
                    path=str(target.relative_to(self._root)),
                    agent_id=agent_id,
                    task_id=task_id,
                )
                bytes_written = len(byte_payload)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(byte_payload)
                bytes_written = len(byte_payload)
                log.info(
                    "workspace_write",
                    path=str(target.relative_to(self._root)),
                    bytes=bytes_written,
                    created=not existed,
                    agent_id=agent_id,
                    task_id=task_id,
                )

            await self._emit_change(
                action="write",
                target=target,
                agent_id=agent_id,
                task_id=task_id,
                extra={"bytes": bytes_written, "created": not existed, "validated": validated},
            )

        return WriteResult(
            path=str(target.relative_to(self._root)).replace(os.sep, "/"),
            bytes_written=bytes_written,
            created=not existed,
            validated=validated,
        )

    async def write_many(
        self,
        files: dict[str, str | bytes],
        *,
        agent_id: str | None = None,
        task_id: str | None = None,
        validate: bool = True,
    ) -> list[WriteResult]:
        """Write a batch atomically per-file (no global rollback on failure)."""

        results: list[WriteResult] = []
        for rel, payload in files.items():
            results.append(
                await self.write_file(
                    rel,
                    payload,
                    agent_id=agent_id,
                    task_id=task_id,
                    validate=validate,
                )
            )
        return results

    async def delete_path(
        self,
        relative_path: str | os.PathLike[str],
        *,
        agent_id: str | None = None,
        task_id: str | None = None,
    ) -> bool:
        """Delete a file or directory inside the sandbox. Returns True if removed."""

        target = self._safe_resolve(relative_path)
        async with self._lock:
            if not target.exists():
                return False
            if self._settings.dry_run:
                log.info(
                    "workspace_delete_dry_run",
                    path=str(target.relative_to(self._root)),
                    agent_id=agent_id,
                    task_id=task_id,
                )
            else:
                if target.is_dir():
                    shutil.rmtree(target)
                else:
                    target.unlink()
                log.info(
                    "workspace_delete",
                    path=str(target.relative_to(self._root)),
                    agent_id=agent_id,
                    task_id=task_id,
                )
            await self._emit_change(
                action="delete",
                target=target,
                agent_id=agent_id,
                task_id=task_id,
                extra={},
            )
        return True

    async def make_directory(
        self,
        relative_path: str | os.PathLike[str],
        *,
        agent_id: str | None = None,
        task_id: str | None = None,
    ) -> bool:
        """Create a directory inside the sandbox. Returns True if created now."""

        target = self._safe_resolve(relative_path)
        async with self._lock:
            existed = target.exists()
            if not self._settings.dry_run:
                target.mkdir(parents=True, exist_ok=True)
            await self._emit_change(
                action="mkdir",
                target=target,
                agent_id=agent_id,
                task_id=task_id,
                extra={"created": not existed},
            )
        return not existed

    def read_file(self, relative_path: str | os.PathLike[str]) -> str:
        """Read a sandbox-relative file as UTF-8 text."""

        target = self._safe_resolve(relative_path)
        if not target.is_file():
            raise WorkspaceError(f"not a file: {relative_path}")
        return target.read_text(encoding="utf-8")

    def file_tree(self) -> dict[str, Any]:
        """Return a serialisable snapshot of the sandbox tree.

        Shape::

            {
              "root": "workspace/project",
              "name": "project",
              "type": "dir",
              "children": [
                {"name": "main.py", "type": "file", "size": 123},
                {"name": "src", "type": "dir", "children": [...]},
              ],
            }
        """

        return {
            "root": self._display_root(),
            **self._tree_node(self._root),
        }

    async def broadcast_tree(
        self,
        *,
        agent_id: str | None = None,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        """Publish a fresh ``workspace_tree`` event and return the snapshot."""

        tree = self.file_tree()
        await self._broker.publish(
            AgentEvent(
                kind="workspace_tree",
                agent_id=agent_id,
                task_id=task_id,
                payload={"tree": tree},
            )
        )
        return tree

    # ---- Internal helpers --------------------------------------------------

    def _resolve_root(self, raw: Path) -> Path:
        """Normalise the sandbox root to an absolute, resolved path."""

        return Path(raw).expanduser().resolve()

    def _display_root(self) -> str:
        """Render the root using forward slashes so the dashboard is OS-agnostic."""

        try:
            rel = self._root.relative_to(Path.cwd().resolve())
            return str(rel).replace(os.sep, "/") or "."
        except ValueError:
            return str(self._root).replace(os.sep, "/")

    def _safe_resolve(self, relative_path: str | os.PathLike[str]) -> Path:
        """Resolve ``relative_path`` and ensure it stays inside the sandbox.

        Rejects absolute paths, drive-letter changes on Windows, and any
        ``..`` segments that would escape the root after resolution.
        """

        raw = os.fspath(relative_path).strip()
        if not raw:
            raise WorkspaceSandboxError("empty path")
        candidate = Path(raw)
        if candidate.is_absolute() or candidate.drive:
            raise WorkspaceSandboxError(f"absolute paths are not allowed: {raw!r}")
        # Pre-emptively block ``..`` -- catches escape attempts on case-insensitive
        # filesystems where strict_relative_to() would still succeed for the
        # final resolved path because of normalisation quirks.
        if any(part == ".." for part in candidate.parts):
            raise WorkspaceSandboxError(f"path traversal is not allowed: {raw!r}")

        resolved = (self._root / candidate).resolve()
        try:
            resolved.relative_to(self._root)
        except ValueError as exc:
            raise WorkspaceSandboxError(
                f"path escapes workspace root: {raw!r} -> {resolved}"
            ) from exc
        return resolved

    @staticmethod
    def _coerce_payload(content: str | bytes) -> tuple[str | None, bytes]:
        """Return (text_or_none, bytes) for downstream validation + write."""

        if isinstance(content, bytes):
            try:
                return content.decode("utf-8"), content
            except UnicodeDecodeError:
                return None, content
        if isinstance(content, str):
            return content, content.encode("utf-8")
        raise TypeError(f"unsupported content type: {type(content).__name__}")

    @staticmethod
    def _validate_payload(target: Path, text: str) -> None:
        """Run extension-specific syntax checks before any disk write."""

        suffix = target.suffix.lower()
        if suffix == ".py":
            try:
                ast.parse(text, filename=target.name)
            except SyntaxError as exc:
                raise WorkspaceValidationError(
                    f"invalid Python in {target.name}: {exc.msg} (line {exc.lineno})"
                ) from exc
            return
        if suffix == ".json":
            try:
                json.loads(text)
            except json.JSONDecodeError as exc:
                raise WorkspaceValidationError(
                    f"invalid JSON in {target.name}: {exc.msg} (line {exc.lineno}, col {exc.colno})"
                ) from exc

    async def _emit_change(
        self,
        *,
        action: str,
        target: Path,
        agent_id: str | None,
        task_id: str | None,
        extra: dict[str, Any],
    ) -> None:
        """Publish workspace_change + workspace_tree for a single mutation."""

        rel = str(target.relative_to(self._root)).replace(os.sep, "/")
        payload: dict[str, Any] = {"action": action, "path": rel, "dry_run": self._settings.dry_run}
        payload.update(extra)
        await self._broker.publish(
            AgentEvent(
                kind="workspace_change",
                agent_id=agent_id,
                task_id=task_id,
                payload=payload,
            )
        )
        # Tree snapshot follows so dashboards can refresh without polling.
        tree = self.file_tree()
        await self._broker.publish(
            AgentEvent(
                kind="workspace_tree",
                agent_id=agent_id,
                task_id=task_id,
                payload={"tree": tree},
            )
        )

    def _tree_node(self, path: Path) -> dict[str, Any]:
        """Recursive dict-of-dicts representation of ``path``."""

        if path.is_dir():
            children: list[dict[str, Any]] = []
            for entry in self._sorted_children(path):
                children.append(self._tree_node(entry))
            return {"name": path.name or path.anchor, "type": "dir", "children": children}
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        return {"name": path.name, "type": "file", "size": size}

    @staticmethod
    def _sorted_children(path: Path) -> Iterable[Path]:
        """Stable directory listing: dirs first, then files, both alpha-sorted."""

        try:
            entries = list(path.iterdir())
        except OSError:
            return []
        entries.sort(key=lambda p: (0 if p.is_dir() else 1, p.name.lower()))
        return entries


_singleton: WorkspaceManager | None = None


def get_workspace_manager() -> WorkspaceManager:
    """Process-wide WorkspaceManager. Lazily instantiated on first use."""

    global _singleton
    if _singleton is None:
        _singleton = WorkspaceManager()
    return _singleton
