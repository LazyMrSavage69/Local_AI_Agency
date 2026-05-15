"""Architect Agent.

Phase 2 role (PROMPT.md): consume a project description string and emit a
system-design Architecture Decision Record as a structured JSON artifact.
Runs on deepseek-coder-v2:8b. Inherits the 2-retry-then-pause policy and
step-by-step reasoning from BaseAgent.
"""

from __future__ import annotations

from typing import Any, ClassVar

from backend.agents.base_agent import AgentOutput, AgentParseError, AgentTask, BaseAgent


class ArchitectAgent(BaseAgent):
    """Produce an ADR for a project description."""

    agent_id: ClassVar[str] = "architect"
    description: ClassVar[str] = "System designer: emits a structured ADR for a project description."
    temperature: ClassVar[float] = 0.2

    # Top-level keys the parser requires in the LLM's JSON artifact.
    REQUIRED_KEYS: ClassVar[frozenset[str]] = frozenset(
        {"project_name", "summary", "stack", "modules", "non_functional"}
    )

    def __init__(self, **kwargs: Any) -> None:
        # Pull the model tag from settings so .env can override deepseek-coder-v2:8b.
        from backend.config import get_settings

        kwargs.setdefault("model", get_settings().architect_model)
        super().__init__(**kwargs)

    # ---- BaseAgent hooks -------------------------------------------------

    def system_prompt(self) -> str:
        return (
            "You are the ARCHITECT agent inside AgentForge, a multi-agent software "
            "engineering platform. Your job is to read a single project description "
            "and produce a precise Architecture Decision Record (ADR) that the "
            "downstream Code Developer agent can implement without further clarification.\n\n"
            "Pick the language, framework, and tooling that *actually fit the user's "
            "request*. You are NOT restricted to any specific stack -- choose what is "
            "idiomatic for the project type. Examples of acceptable picks:\n"
            "  - 'A REST API for a todo app'              -> FastAPI + SQLite, OR Express + SQLite, OR Go + Gin.\n"
            "  - 'A react app to calculate fibonacci'     -> React 18 + Vite + Tailwind, frontend-only.\n"
            "  - 'A Vue dashboard'                        -> Vue 3 + Vite + Tailwind.\n"
            "  - 'A CLI tool to rename files'             -> Python with argparse/typer, OR Rust with clap.\n"
            "  - 'A scraper that runs every hour'         -> Python + httpx + APScheduler.\n"
            "  - 'A static landing page'                  -> plain HTML + CSS, no framework.\n"
            "  - 'A Discord bot'                          -> Node + discord.js, OR Python + discord.py.\n"
            "Prefer mature, mainstream choices. Do not invent obscure frameworks.\n\n"
            "Required output schema (top-level JSON object):\n"
            "  - project_name (string)\n"
            "  - summary (string, 1-3 sentences describing what will be built)\n"
            "  - stack (object describing the technical choices). Suggested keys -- include\n"
            "      whichever apply:\n"
            "        language          (e.g. 'python', 'typescript', 'go', 'rust')\n"
            "        framework         (e.g. 'fastapi', 'express', 'react', 'vue', 'gin', 'cli')\n"
            "        build_tool        (e.g. 'vite', 'cargo', 'go', 'pip')\n"
            "        package_manager   (e.g. 'npm', 'pip', 'cargo', 'go mod')\n"
            "        database          (e.g. 'sqlite', 'postgres', 'none')\n"
            "        test_framework    (e.g. 'pytest', 'vitest', 'jest', 'go test')\n"
            "        deployment        (e.g. 'docker', 'static', 'native')\n"
            "  - modules (array of objects: name, responsibility, plus the\n"
            "      one of key_endpoints / key_views / key_commands / key_files that fits the\n"
            "      stack). At least one module is required.\n"
            "  - data_model (array; required only for stacks that persist data, otherwise\n"
            "      emit []). Each entity: {entity, fields[{name,type,nullable?,unique?}],\n"
            "      relationships[]}.\n"
            "  - non_functional (object: security, observability, scaling, testing -- one\n"
            "      sentence each)\n"
            "  - open_questions (array of strings; may be empty)\n\n"
            "Constraints (universal):\n"
            "  - The platform runs locally on a 4GB-VRAM laptop. No microservices, no\n"
            "    queues, no external SaaS dependencies, nothing that requires Kubernetes.\n"
            "  - Prefer single-process, single-binary deployments where possible.\n"
            "  - Pick a license-friendly, well-maintained ecosystem.\n"
        )

    def build_user_message(self, task: AgentTask) -> str:
        notes = ""
        prior_error = task.context.get("_previous_error") if isinstance(task.context, dict) else None
        if prior_error:
            notes = f"\n\nPrior attempt failure context: {prior_error}\n"
        return (
            f"Project description:\n{task.instruction}\n"
            f"{notes}"
            "Produce the ADR now. Reasoning section first (numbered steps), then a single "
            "fenced ```json``` block matching the schema."
        )

    def parse_response(self, content: str, task: AgentTask) -> AgentOutput:
        data = self.extract_json_block(content)
        self._validate_adr(data)
        reasoning = self._extract_reasoning(content) or "(no reasoning trace)"
        return AgentOutput(
            task_id=task.task_id,
            agent_id=self.agent_id,
            status="success",
            artifacts={"adr": data},
            reasoning=reasoning,
            next_suggested_agent="code_dev",
        )

    # ---- Validation ------------------------------------------------------

    @classmethod
    def _validate_adr(cls, data: dict[str, Any]) -> None:
        missing = cls.REQUIRED_KEYS - set(data.keys())
        if missing:
            raise AgentParseError(f"ADR missing required keys: {sorted(missing)}")

        if not isinstance(data.get("modules"), list) or not data["modules"]:
            raise AgentParseError("ADR.modules must be a non-empty array")
        for i, mod in enumerate(data["modules"]):
            if not isinstance(mod, dict):
                raise AgentParseError(f"modules[{i}] is not an object")
            for field in ("name", "responsibility"):
                if field not in mod:
                    raise AgentParseError(f"modules[{i}] missing '{field}'")

        if not isinstance(data.get("stack"), dict) or not data["stack"]:
            raise AgentParseError("ADR.stack must be a non-empty object")

        # data_model is optional now -- some projects (CLI tools, static
        # sites, fibonacci calculators) genuinely have nothing to persist.
        # If present, it must be a list with the documented shape; if
        # absent we treat it as empty.
        if "data_model" in data:
            data_model = data["data_model"]
            if not isinstance(data_model, list):
                raise AgentParseError("ADR.data_model must be an array when present")
            for i, ent in enumerate(data_model):
                if not isinstance(ent, dict):
                    raise AgentParseError(f"data_model[{i}] is not an object")
                if "entity" not in ent or "fields" not in ent:
                    raise AgentParseError(f"data_model[{i}] missing entity/fields")
                if not isinstance(ent["fields"], list) or not ent["fields"]:
                    raise AgentParseError(f"data_model[{i}].fields must be a non-empty array")
