"""Backend Dev Agent.

Phase 2 role (PROMPT.md): consume the Architect's ADR and emit FastAPI
boilerplate as a structured artifact (list of `{path, content}` files).
Validates every emitted .py file with ast.parse before declaring success
(CLAUDE.md: "Validate before writing - generated code must pass syntax
check before writing to workspace/").
"""

from __future__ import annotations

import ast
import json
import re
from typing import Any, ClassVar

from backend.agents.base_agent import AgentOutput, AgentParseError, AgentTask, BaseAgent


class BackendDevAgent(BaseAgent):
    """Generate FastAPI source files from an ADR."""

    agent_id: ClassVar[str] = "backend_dev"
    description: ClassVar[str] = "Backend developer: emits FastAPI files from an ADR."
    temperature: ClassVar[float] = 0.15

    # Permitted file extensions in the artifact. Everything else is rejected to
    # keep this agent's output well within the strict security tier.
    ALLOWED_EXTENSIONS: ClassVar[frozenset[str]] = frozenset(
        {".py", ".txt", ".md", ".env.example", ".cfg", ".toml", ".ini"}
    )

    # Quick blacklist applied to every file path regardless of extension. Mirrors
    # the strict security tier from .env.example.
    PATH_BLACKLIST: ClassVar[tuple[str, ...]] = (
        ".env",
        ".git",
        ".ssh",
        "node_modules",
        "__pycache__",
    )

    def __init__(self, **kwargs: Any) -> None:
        from backend.config import get_settings

        kwargs.setdefault("model", get_settings().backend_dev_model)
        super().__init__(**kwargs)

    # ---- BaseAgent hooks -------------------------------------------------

    def system_prompt(self) -> str:
        return (
            "You are the BACKEND DEVELOPER agent inside AgentForge. You consume an "
            "Architecture Decision Record (ADR) produced by the Architect agent and "
            "emit production-shaped FastAPI source files.\n\n"
            "Required output schema (top-level JSON object):\n"
            "  - files (array of objects: path, content, language)\n"
            "      * path is a POSIX-style relative path (no leading /, no .., no drive "
            "letters). Allowed extensions: .py, .txt, .md, .cfg, .toml, .ini.\n"
            "      * content is the full file body as a string.\n"
            "      * language is 'python' for .py files; otherwise the file extension.\n"
            "  - summary (string, one paragraph)\n\n"
            "Constraints (non-negotiable):\n"
            "  - Use FastAPI + Pydantic v2 + SQLModel or SQLAlchemy 2.x.\n"
            "  - Async endpoints everywhere; no blocking I/O in handlers.\n"
            "  - Type hints on every function.\n"
            "  - No `requests`, `urllib`, `socket`, `os.system`, `subprocess` with "
            "shell=True, `eval`, `exec`, or `pickle` anywhere in the output.\n"
            "  - No secrets in source; use os.getenv() with .env loaded by python-dotenv.\n"
            "  - Always include a requirements.txt with pinned versions.\n"
            "  - At minimum emit: main.py (FastAPI app + routers wired), models.py "
            "(SQLModel/SQLAlchemy entities), schemas.py (Pydantic I/O models), "
            "database.py (engine + session), and at least one router file per module "
            "from the ADR.\n"
            "  - Every .py file must be syntactically valid Python -- it will be parsed "
            "with ast.parse before acceptance.\n"
        )

    def build_user_message(self, task: AgentTask) -> str:
        adr = self._extract_adr(task.previous_outputs)
        if adr is None:
            raise AgentParseError(
                "backend_dev requires an 'architect' entry in previous_outputs with artifacts.adr"
            )
        prior_error = task.context.get("_previous_error") if isinstance(task.context, dict) else None
        notes = f"\n\nPrior attempt failure context: {prior_error}\n" if prior_error else ""
        return (
            "Architecture Decision Record:\n```json\n"
            + json.dumps(adr, indent=2)
            + "\n```"
            + notes
            + "\n\nProduce the FastAPI scaffold now. Reasoning section first (numbered steps), "
            "then a single fenced ```json``` block matching the schema."
        )

    def parse_response(self, content: str, task: AgentTask) -> AgentOutput:
        data = self.extract_json_block(content)
        files = self._validate_files(data)
        reasoning = self._extract_reasoning(content) or "(no reasoning trace)"
        return AgentOutput(
            task_id=task.task_id,
            agent_id=self.agent_id,
            status="success",
            artifacts={
                "files": files,
                "summary": str(data.get("summary", ""))[:2000],
                "file_count": len(files),
            },
            reasoning=reasoning,
            next_suggested_agent="security_auditor",
        )

    # ---- Validation ------------------------------------------------------

    @classmethod
    def _validate_files(cls, data: dict[str, Any]) -> list[dict[str, Any]]:
        if not isinstance(data.get("files"), list) or not data["files"]:
            raise AgentParseError("output.files must be a non-empty array")

        seen_paths: set[str] = set()
        validated: list[dict[str, Any]] = []
        for i, entry in enumerate(data["files"]):
            if not isinstance(entry, dict):
                raise AgentParseError(f"files[{i}] is not an object")
            path = entry.get("path")
            content = entry.get("content")
            if not isinstance(path, str) or not path.strip():
                raise AgentParseError(f"files[{i}].path is required and must be a non-empty string")
            if not isinstance(content, str):
                raise AgentParseError(f"files[{i}].content is required and must be a string")
            cls._validate_path(path)
            if path in seen_paths:
                raise AgentParseError(f"files[{i}].path '{path}' is duplicated")
            seen_paths.add(path)

            if path.endswith(".py"):
                cls._validate_python_syntax(path, content)
                cls._validate_forbidden_imports(path, content)

            validated.append(
                {
                    "path": path,
                    "content": content,
                    "language": entry.get("language") or cls._guess_language(path),
                    "size_bytes": len(content.encode("utf-8")),
                }
            )
        return validated

    @classmethod
    def _validate_path(cls, path: str) -> None:
        if path.startswith("/") or path.startswith("\\"):
            raise AgentParseError(f"path '{path}' must be relative, not absolute")
        if ".." in path.split("/") or ".." in path.split("\\"):
            raise AgentParseError(f"path '{path}' contains '..' traversal")
        if ":" in path:
            raise AgentParseError(f"path '{path}' contains a drive separator")
        for needle in cls.PATH_BLACKLIST:
            for part in re.split(r"[\\/]", path):
                if part == needle:
                    raise AgentParseError(f"path '{path}' touches blacklisted segment '{needle}'")
        ext = "." + path.rsplit(".", 1)[-1] if "." in path else ""
        # requirements.txt and similar bare filenames are common; allow them.
        if ext and ext not in cls.ALLOWED_EXTENSIONS and not path.endswith("requirements.txt"):
            raise AgentParseError(
                f"path '{path}' uses disallowed extension '{ext}' (allowed: {sorted(cls.ALLOWED_EXTENSIONS)})"
            )

    @classmethod
    def _validate_python_syntax(cls, path: str, source: str) -> None:
        try:
            ast.parse(source, filename=path)
        except SyntaxError as exc:
            raise AgentParseError(
                f"file '{path}' has invalid Python syntax at line {exc.lineno}: {exc.msg}"
            ) from exc

    @classmethod
    def _validate_forbidden_imports(cls, path: str, source: str) -> None:
        """Enforce the strict security tier (Group E) on generated agent output."""

        forbidden = {
            "requests": "use httpx.AsyncClient instead",
            "urllib": "use httpx.AsyncClient instead",
            "urllib.request": "use httpx.AsyncClient instead",
            "socket": "no raw networking allowed",
            "pickle": "use json instead",
            "subprocess": "no subprocess calls in generated code",
            "shlex": "no subprocess calls in generated code",
        }
        forbidden_calls = {
            "eval": "eval() is forbidden",
            "exec": "exec() is forbidden",
            "compile": "compile() is forbidden",
        }
        try:
            tree = ast.parse(source, filename=path)
        except SyntaxError:
            # Already reported by _validate_python_syntax.
            return
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in forbidden:
                        raise AgentParseError(
                            f"file '{path}' imports forbidden module '{alias.name}': {forbidden[alias.name]}"
                        )
            elif isinstance(node, ast.ImportFrom) and node.module:
                root = node.module.split(".")[0]
                if root in forbidden:
                    raise AgentParseError(
                        f"file '{path}' imports forbidden module '{node.module}': {forbidden[root]}"
                    )
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id in forbidden_calls:
                    raise AgentParseError(
                        f"file '{path}' calls forbidden builtin '{node.func.id}': "
                        f"{forbidden_calls[node.func.id]}"
                    )
            elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                if node.value.id == "os" and node.attr == "system":
                    raise AgentParseError(
                        f"file '{path}' calls os.system(); forbidden under strict tier"
                    )

    @staticmethod
    def _guess_language(path: str) -> str:
        if path.endswith(".py"):
            return "python"
        if path.endswith(".md"):
            return "markdown"
        if path.endswith(".toml"):
            return "toml"
        return path.rsplit(".", 1)[-1] if "." in path else "text"

    @staticmethod
    def _extract_adr(previous_outputs: list[dict[str, Any]]) -> dict[str, Any] | None:
        for output in reversed(previous_outputs):
            if output.get("agent_id") == "architect" and output.get("status") == "success":
                adr = (output.get("artifacts") or {}).get("adr")
                if isinstance(adr, dict):
                    return adr
        return None
