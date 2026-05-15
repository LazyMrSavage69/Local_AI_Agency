"""Centralised runtime configuration loaded from environment variables.

All settings are surfaced through the AgentForgeSettings singleton so the rest
of the backend never calls os.getenv() directly. Values map 1:1 onto the
decisions captured in PROMPT.md Phase 0 Groups A-E.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class AgentForgeSettings(BaseSettings):
    """Runtime configuration.

    Sourced from environment variables and an optional .env file at the repo
    root. All defaults are tuned to the Phase 0 Group A-E answers so the
    backend boots safely even when .env is missing.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Group A: Project scope -------------------------------------------------
    dry_run: bool = Field(default=False, description="Skip workspace writes; emit [DRY RUN] traces only.")
    workspace_root: Path = Field(default=Path("./workspace/project"))

    # --- Group B: Agent behavior ------------------------------------------------
    max_retries: int = Field(default=2, ge=0, le=5, description="Auto-retry attempts before pausing for approval.")
    reasoning_style: Literal["step_by_step", "direct"] = Field(default="step_by_step")

    # --- Group C: Memory --------------------------------------------------------
    enable_chroma: bool = Field(default=True)
    chroma_path: Path = Field(default=Path("./memory/chroma"))
    task_log_path: Path = Field(default=Path("./memory/task_log.json"))

    # --- Group D: Dashboard (server-side flags consumed by frontend) ------------
    activity_feed_autoscroll: bool = Field(default=True)
    approval_destructive_requires_typed: bool = Field(default=True)

    # --- Group E: Security & deployment ----------------------------------------
    bind_host: str = Field(default="127.0.0.1")
    bind_port: int = Field(default=8000)
    cors_origin: str = Field(default="http://localhost:5173")
    git_auto_commit: bool = Field(default=False)
    security_tier: Literal["baseline", "extended", "strict"] = Field(default="strict")

    # --- Ollama runtime --------------------------------------------------------
    ollama_host: str = Field(default="http://localhost:11434")
    ollama_request_timeout_s: float = Field(default=300.0)
    architect_model: str = Field(default="qwen2.5-coder:7b")
    backend_dev_model: str = Field(default="qwen2.5-coder:7b")
    security_auditor_model: str = Field(default="qwen2.5-coder:3b")
    supervisor_model: str = Field(default="qwen2.5-coder:3b")

    # --- Startup behavior ------------------------------------------------------
    run_pip_audit_on_startup: bool = Field(default=True)

    @property
    def cors_origins(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origin.split(",") if origin.strip()]


@lru_cache(maxsize=1)
def get_settings() -> AgentForgeSettings:
    """Return the cached settings singleton."""

    return AgentForgeSettings()
