"""Frontend Dev Agent.

Role: consume the Architect's ADR and emit a React 18 + Vite + Tailwind SPA
as a structured artifact (list of ``{path, content}`` files). Mirrors the
shape of :class:`backend.agents.backend_dev.BackendDevAgent` so the
Supervisor's ``_persist_artifacts`` step can write the files to disk
without per-agent special-casing.

Validation enforces the strict security tier (Group E):
  - allowed extensions: .jsx, .tsx, .js, .ts, .css, .html, .json, .md, .svg
  - relative paths only, no ``..``, no drive separators, no blacklisted
    segments (``.env``, ``.git``, ``node_modules`` etc.)
  - JSON files (``package.json``, ``tsconfig.json``, ...) are parsed with
    ``json.loads`` before acceptance
  - JS/JSX/TS/TSX files are scanned for forbidden patterns (``eval``,
    ``Function(``, ``dangerouslySetInnerHTML``, raw ``<script>`` injection)

The agent itself does not run a real JS parser -- the WorkspaceManager
performs the final on-disk syntax check for files where it has a checker
(``.json`` only at present); JS syntax is the user's problem if the model
produces it. The ``forbidden pattern`` scan still gives us a security
backstop that matches what the BackendDevAgent does for Python.
"""

from __future__ import annotations

import json
import re
from typing import Any, ClassVar

from backend.agents.base_agent import AgentOutput, AgentParseError, AgentTask, BaseAgent


class FrontendDevAgent(BaseAgent):
    """Generate React/Vite source files from an ADR."""

    agent_id: ClassVar[str] = "frontend_dev"
    description: ClassVar[str] = (
        "Frontend developer: emits a React 18 + Vite + Tailwind SPA from an ADR."
    )
    temperature: ClassVar[float] = 0.15

    ALLOWED_EXTENSIONS: ClassVar[frozenset[str]] = frozenset(
        {
            ".jsx",
            ".tsx",
            ".js",
            ".ts",
            ".mjs",
            ".cjs",
            ".css",
            ".html",
            ".json",
            ".md",
            ".svg",
            ".txt",
        }
    )

    PATH_BLACKLIST: ClassVar[tuple[str, ...]] = (
        ".env",
        ".git",
        ".ssh",
        "node_modules",
        "__pycache__",
        "dist",
        ".vite",
    )

    # Patterns we refuse to write. Mirrors the BackendDev agent's forbidden
    # imports list -- any of these in JS/JSX/TS/TSX is rejected so a small
    # model can't slip through XSS or remote-code-loading boilerplate.
    FORBIDDEN_PATTERNS: ClassVar[tuple[tuple[str, str], ...]] = (
        (r"\beval\s*\(", "eval() is forbidden"),
        (r"\bnew\s+Function\s*\(", "new Function() is forbidden"),
        (r"\bdangerouslySetInnerHTML\b", "dangerouslySetInnerHTML is forbidden"),
        (r"document\.write\s*\(", "document.write() is forbidden"),
        (r"<script[^>]*src\s*=\s*[\"\']https?://", "remote <script src> injection is forbidden"),
        (r"\baxios\b", "axios is forbidden; use native fetch()"),
        (r"socket\.io", "socket.io is forbidden; use the native WebSocket API"),
    )

    def __init__(self, **kwargs: Any) -> None:
        from backend.config import get_settings

        # Re-use the backend_dev model setting unless the caller overrides;
        # avoids adding yet another env var while keeping config flexible.
        kwargs.setdefault("model", get_settings().backend_dev_model)
        super().__init__(**kwargs)

    # ---- BaseAgent hooks -------------------------------------------------

    def system_prompt(self) -> str:
        return (
            "You are the FRONTEND DEVELOPER agent inside AgentForge. You consume an "
            "Architecture Decision Record (ADR) produced by the Architect agent and "
            "emit a small, production-shaped React 18 + Vite + Tailwind SPA.\n\n"
            "Required output schema (top-level JSON object):\n"
            "  - files (array of objects: path, content, language)\n"
            "      * path is a POSIX-style relative path (no leading /, no .., no drive "
            "letters). Allowed extensions: .jsx, .tsx, .js, .ts, .css, .html, .json, "
            ".md, .svg.\n"
            "      * content is the full file body as a string.\n"
            "      * language is e.g. 'jsx', 'tsx', 'js', 'css', 'json'.\n"
            "  - summary (string, one paragraph)\n\n"
            "Constraints (non-negotiable):\n"
            "  - React 18 functional components with hooks. No class components.\n"
            "  - Vite + Tailwind. No Next.js, no Create-React-App, no Webpack configs.\n"
            "  - Use the native fetch() and native WebSocket API. Do NOT import axios or "
            "socket.io.\n"
            "  - Do NOT use eval(), new Function(), dangerouslySetInnerHTML, or document.write.\n"
            "  - Do NOT load remote <script src=\"https://...\">; bundle everything via npm.\n"
            "  - Always include: index.html, package.json, vite.config.js, tailwind.config.js, "
            "postcss.config.js, src/main.jsx, src/App.jsx, src/index.css, plus one component "
            "file per view in the ADR.\n"
            "  - package.json must list react, react-dom, vite, @vitejs/plugin-react, tailwindcss, "
            "postcss, autoprefixer with sane recent versions.\n"
            "  - No secrets in source. Read configuration from import.meta.env if needed.\n"
            "  - Every JSON file emitted must be valid JSON (parseable with JSON.parse).\n"
        )

    def build_user_message(self, task: AgentTask) -> str:
        adr = self._extract_adr(task.previous_outputs)
        if adr is None:
            raise AgentParseError(
                "frontend_dev requires an 'architect' entry in previous_outputs with artifacts.adr"
            )
        prior_error = task.context.get("_previous_error") if isinstance(task.context, dict) else None
        notes = f"\n\nPrior attempt failure context: {prior_error}\n" if prior_error else ""
        return (
            "Architecture Decision Record:\n```json\n"
            + json.dumps(adr, indent=2)
            + "\n```"
            + notes
            + "\n\nProduce the React 18 + Vite + Tailwind SPA now. Reasoning section first "
            "(numbered steps), then a single fenced ```json``` block matching the schema."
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

            if path.endswith(".json"):
                cls._validate_json(path, content)
            if path.rsplit(".", 1)[-1] in {"js", "jsx", "ts", "tsx", "mjs", "cjs"}:
                cls._validate_forbidden_patterns(path, content)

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
        # Bare filenames like 'package.json' are caught by the .json branch
        # above. Anything else without an extension is suspect.
        if ext and ext not in cls.ALLOWED_EXTENSIONS:
            raise AgentParseError(
                f"path '{path}' uses disallowed extension '{ext}' "
                f"(allowed: {sorted(cls.ALLOWED_EXTENSIONS)})"
            )

    @staticmethod
    def _validate_json(path: str, source: str) -> None:
        try:
            json.loads(source)
        except json.JSONDecodeError as exc:
            raise AgentParseError(
                f"file '{path}' has invalid JSON at line {exc.lineno} col {exc.colno}: {exc.msg}"
            ) from exc

    @classmethod
    def _validate_forbidden_patterns(cls, path: str, source: str) -> None:
        for pattern, reason in cls.FORBIDDEN_PATTERNS:
            if re.search(pattern, source):
                raise AgentParseError(f"file '{path}' violates security rule: {reason}")

    @staticmethod
    def _guess_language(path: str) -> str:
        ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
        return {
            "jsx": "jsx",
            "tsx": "tsx",
            "js": "javascript",
            "ts": "typescript",
            "css": "css",
            "html": "html",
            "json": "json",
            "md": "markdown",
            "svg": "svg",
        }.get(ext, ext or "text")

    @staticmethod
    def _extract_adr(previous_outputs: list[dict[str, Any]]) -> dict[str, Any] | None:
        for output in reversed(previous_outputs):
            if output.get("agent_id") == "architect" and output.get("status") == "success":
                adr = (output.get("artifacts") or {}).get("adr")
                if isinstance(adr, dict):
                    return adr
        return None
