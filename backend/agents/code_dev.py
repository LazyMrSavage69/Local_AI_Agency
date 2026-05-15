"""Code Dev Agent.

Stack-agnostic developer. Replaces the specialised ``backend_dev`` /
``frontend_dev`` pair with a single agent that takes whatever stack the
Architect picked and emits the corresponding files. Works for FastAPI,
Express, Vue, Svelte, Go, Rust, CLI tools, infrastructure manifests, and
anything else the underlying model can produce.

Compared to the specialists:
  - **Allowed extensions** are a much broader set of code/config/markup
    formats (see :attr:`ALLOWED_EXTENSIONS`). A short list of bare filenames
    commonly used without extensions (``Dockerfile``, ``Makefile``,
    ``go.mod``, ``Cargo.toml``...) is also accepted.
  - **Forbidden imports** are dropped. ``subprocess``, ``socket``,
    ``pickle``, ``urllib`` are all legitimate in CLIs, ML pipelines and
    network tools, so we no longer reject them. We *still* enforce the
    universally dangerous patterns: ``eval``, ``exec``, ``new Function(``,
    ``dangerouslySetInnerHTML``, raw remote ``<script src>`` injection,
    and ``os.system`` / ``shell=True``.
  - **Per-language validation** stays where we have a clean parser:
    ``.py`` via :mod:`ast`, ``.json`` via :func:`json.loads`. Everything
    else is accepted as text and re-validated downstream by the
    :class:`backend.utils.workspace_manager.WorkspaceManager` writer.

Path safety (no ``..``, no absolute paths, no drive separators, no
blacklisted segments) is identical to the specialists -- this is the
sandbox guarantee, not a stack concern.
"""

from __future__ import annotations

import ast
import json
import re
from typing import Any, ClassVar

from backend.agents.base_agent import AgentOutput, AgentParseError, AgentTask, BaseAgent


class CodeDevAgent(BaseAgent):
    """Generic dev agent: produces files for any stack chosen by the Architect."""

    agent_id: ClassVar[str] = "code_dev"
    description: ClassVar[str] = (
        "Generic developer: emits source files in whatever stack the Architect picked."
    )
    temperature: ClassVar[float] = 0.15

    # Broad but bounded. Any extension not in this set is rejected so the
    # agent can't, say, write `.exe` or `.dll` blobs into the workspace.
    ALLOWED_EXTENSIONS: ClassVar[frozenset[str]] = frozenset(
        {
            # Languages
            ".py",
            ".js",
            ".jsx",
            ".ts",
            ".tsx",
            ".mjs",
            ".cjs",
            ".go",
            ".rs",
            ".java",
            ".kt",
            ".kts",
            ".swift",
            ".rb",
            ".php",
            ".cs",
            ".fs",
            ".vb",
            ".cpp",
            ".cc",
            ".cxx",
            ".c",
            ".h",
            ".hpp",
            ".hxx",
            ".lua",
            ".dart",
            ".scala",
            ".clj",
            ".cljs",
            ".ex",
            ".exs",
            ".erl",
            ".elm",
            ".ml",
            ".mli",
            ".hs",
            ".r",
            ".jl",
            # Scripts
            ".sh",
            ".bash",
            ".zsh",
            ".fish",
            ".ps1",
            ".bat",
            # Frontend
            ".html",
            ".htm",
            ".css",
            ".scss",
            ".sass",
            ".less",
            ".styl",
            ".vue",
            ".svelte",
            ".astro",
            # Templates
            ".jinja",
            ".jinja2",
            ".j2",
            ".tmpl",
            ".tpl",
            ".ejs",
            ".pug",
            ".hbs",
            ".mustache",
            ".liquid",
            # Markup
            ".md",
            ".mdx",
            ".rst",
            ".txt",
            ".adoc",
            # Config / data formats
            ".json",
            ".jsonc",
            ".json5",
            ".yaml",
            ".yml",
            ".toml",
            ".ini",
            ".cfg",
            ".conf",
            ".properties",
            # Schemas / queries
            ".graphql",
            ".gql",
            ".proto",
            ".sql",
            # Build / infra
            ".dockerfile",
            ".containerfile",
            ".tf",
            ".tfvars",
            ".hcl",
            ".nix",
            ".lock",
            # Misc text
            ".svg",
            ".env.example",
            ".gitignore",
            ".dockerignore",
            ".editorconfig",
            ".prettierrc",
            ".eslintrc",
            ".babelrc",
        }
    )

    # Common bare filenames (no extension) we still want to accept. Matched
    # case-sensitively except where conventionally case-flexible.
    ALLOWED_BARE_FILENAMES: ClassVar[frozenset[str]] = frozenset(
        {
            "Dockerfile",
            "Containerfile",
            "Makefile",
            "GNUmakefile",
            "Procfile",
            "Brewfile",
            "Rakefile",
            "Gemfile",
            "Vagrantfile",
            "Justfile",
            "go.mod",
            "go.sum",
            "Cargo.toml",
            "Cargo.lock",
            "package.json",
            "package-lock.json",
            "yarn.lock",
            "pnpm-lock.yaml",
            "tsconfig.json",
            "jsconfig.json",
            "requirements.txt",
            "requirements-dev.txt",
            "Pipfile",
            "Pipfile.lock",
            "pyproject.toml",
            "poetry.lock",
            "setup.py",
            "setup.cfg",
            "MANIFEST.in",
            "README",
            "README.md",
            "LICENSE",
            "LICENCE",
            "CHANGELOG",
            "CHANGELOG.md",
            "AUTHORS",
            "CONTRIBUTORS",
            "CONTRIBUTING.md",
            "CODE_OF_CONDUCT.md",
            ".gitignore",
            ".dockerignore",
            ".editorconfig",
            ".env.example",
            ".prettierrc",
            ".eslintrc",
            ".babelrc",
            ".nvmrc",
            ".python-version",
        }
    )

    # Path segments we always reject.
    PATH_BLACKLIST: ClassVar[tuple[str, ...]] = (
        ".env",
        ".git",
        ".ssh",
        ".aws",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        "dist",
        "build",
        ".vite",
    )

    # Universally-dangerous code patterns. Language-agnostic regex; over-
    # broad on purpose. The model can't claim "but I needed eval()".
    FORBIDDEN_PATTERNS: ClassVar[tuple[tuple[str, str], ...]] = (
        (r"\beval\s*\(", "eval() is forbidden"),
        (r"\bexec\s*\(", "exec() is forbidden"),
        (r"\bnew\s+Function\s*\(", "new Function() is forbidden"),
        (r"\bdangerouslySetInnerHTML\b", "dangerouslySetInnerHTML is forbidden"),
        (
            r"<script[^>]*src\s*=\s*[\"\']https?://(?!localhost|127\.0\.0\.1)",
            "remote <script src> injection is forbidden",
        ),
        (r"\bos\.system\s*\(", "os.system() is forbidden; use a structured subprocess call"),
        (r"shell\s*=\s*True", "subprocess shell=True is forbidden"),
    )

    def __init__(self, **kwargs: Any) -> None:
        from backend.config import get_settings

        # Re-use the backend_dev model setting -- this is the strongest
        # code model we have configured. Falls back to .env override.
        kwargs.setdefault("model", get_settings().backend_dev_model)
        super().__init__(**kwargs)

    # ---- BaseAgent hooks -------------------------------------------------

    def system_prompt(self) -> str:
        return (
            "You are the CODE DEVELOPER agent inside AgentForge. You consume an "
            "Architecture Decision Record (ADR) produced by the Architect agent and "
            "emit a complete set of source files for the chosen stack. The stack "
            "(language, framework, build tool, etc.) is dictated by the ADR; do NOT "
            "second-guess it. If the ADR says Go + Gin, write Go + Gin. If it says "
            "Vue + Vite, write Vue + Vite. If it says a CLI in Rust, write Rust.\n\n"
            "Required output schema (top-level JSON object):\n"
            "  - files (array of objects: path, content, language)\n"
            "      * path is a POSIX-style relative path (no leading /, no .., no drive "
            "letters).\n"
            "      * content is the full file body as a string.\n"
            "      * language is the primary language tag (e.g. 'python', 'typescript', "
            "'go', 'vue', 'json', 'dockerfile').\n"
            "  - summary (string, one paragraph describing what was produced and how it "
            "maps to the ADR's modules)\n\n"
            "Hard constraints (security tier, non-negotiable, language-agnostic):\n"
            "  - Do NOT use eval(), exec(), new Function(), dangerouslySetInnerHTML, "
            "document.write, os.system(), or subprocess shell=True.\n"
            "  - Do NOT load remote scripts via <script src=\"https://...\"> -- bundle "
            "everything via the language's package manager.\n"
            "  - Do NOT hard-code secrets. Read from environment variables.\n"
            "  - Paths must be relative; never use absolute paths or '..' segments.\n\n"
            "Quality expectations:\n"
            "  - Type hints / type annotations where the language supports them.\n"
            "  - Always include a build manifest (package.json, Cargo.toml, go.mod, "
            "requirements.txt, pyproject.toml...) appropriate to the stack.\n"
            "  - Always include a README.md describing how to run the project.\n"
            "  - Every JSON file emitted must be valid JSON.\n"
            "  - Every Python file emitted must be syntactically valid (it will be "
            "parsed with ast.parse before acceptance).\n"
        )

    def build_user_message(self, task: AgentTask) -> str:
        adr = self._extract_adr(task.previous_outputs)
        if adr is None:
            raise AgentParseError(
                "code_dev requires an 'architect' entry in previous_outputs with artifacts.adr"
            )
        prior_error = task.context.get("_previous_error") if isinstance(task.context, dict) else None
        notes = f"\n\nPrior attempt failure context: {prior_error}\n" if prior_error else ""
        return (
            "Architecture Decision Record:\n```json\n"
            + json.dumps(adr, indent=2)
            + "\n```"
            + notes
            + "\n\nProduce the project files now. Reasoning section first (numbered "
            "steps), then a single fenced ```json``` block matching the schema."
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
            if path.endswith(".json") or path.split("/")[-1] in {
                "package.json",
                "tsconfig.json",
                "jsconfig.json",
                "package-lock.json",
            }:
                cls._validate_json(path, content)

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
        # Accept any path whose leaf is in ALLOWED_BARE_FILENAMES (handles
        # 'Dockerfile', 'Makefile', 'go.mod', etc.) regardless of extension.
        leaf = re.split(r"[\\/]", path)[-1]
        if leaf in cls.ALLOWED_BARE_FILENAMES:
            return
        ext = "." + leaf.rsplit(".", 1)[-1].lower() if "." in leaf else ""
        if not ext or ext not in cls.ALLOWED_EXTENSIONS:
            raise AgentParseError(
                f"path '{path}' uses disallowed extension '{ext or '(none)'}'. "
                f"Add the file under one of the supported extensions or use a "
                f"recognised bare filename."
            )

    @staticmethod
    def _validate_python_syntax(path: str, source: str) -> None:
        try:
            ast.parse(source, filename=path)
        except SyntaxError as exc:
            raise AgentParseError(
                f"file '{path}' has invalid Python syntax at line {exc.lineno}: {exc.msg}"
            ) from exc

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
        leaf = re.split(r"[\\/]", path)[-1]
        if leaf in {"Dockerfile", "Containerfile"}:
            return "dockerfile"
        if leaf in {"Makefile", "GNUmakefile"}:
            return "makefile"
        if leaf == "go.mod":
            return "go"
        if leaf == "Cargo.toml":
            return "toml"
        ext = leaf.rsplit(".", 1)[-1].lower() if "." in leaf else ""
        common = {
            "py": "python",
            "js": "javascript",
            "jsx": "jsx",
            "ts": "typescript",
            "tsx": "tsx",
            "go": "go",
            "rs": "rust",
            "java": "java",
            "kt": "kotlin",
            "rb": "ruby",
            "php": "php",
            "cs": "csharp",
            "cpp": "cpp",
            "c": "c",
            "lua": "lua",
            "vue": "vue",
            "svelte": "svelte",
            "html": "html",
            "css": "css",
            "scss": "scss",
            "json": "json",
            "yml": "yaml",
            "yaml": "yaml",
            "toml": "toml",
            "md": "markdown",
        }
        return common.get(ext, ext or "text")

    @staticmethod
    def _extract_adr(previous_outputs: list[dict[str, Any]]) -> dict[str, Any] | None:
        for output in reversed(previous_outputs):
            if output.get("agent_id") == "architect" and output.get("status") == "success":
                adr = (output.get("artifacts") or {}).get("adr")
                if isinstance(adr, dict):
                    return adr
        return None
