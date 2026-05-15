"""Async wrapper around the Ollama Python SDK.

Enforces the CLAUDE.md hardware constraint: one LLM call at a time, one model
resident at a time. The module-level asyncio.Lock serialises every call,
and an explicit unload step runs before any model swap so the 4GB RTX 2050
never holds two checkpoints at once.

Outbound HTTP is restricted to the configured Ollama host (default
http://localhost:11434) and uses the SDK's internal httpx.AsyncClient -- we
never construct our own requests session and never call `requests`.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
import ollama

from backend.config import get_settings
from backend.utils.logging_config import get_logger

log = get_logger(__name__)


class OllamaError(RuntimeError):
    """Raised when an Ollama request fails or the daemon is unreachable."""


@dataclass(slots=True)
class ChatResult:
    """Normalised non-streaming chat response."""

    model: str
    content: str
    prompt_tokens: int
    completion_tokens: int
    total_duration_ms: float


class OllamaClient:
    """Async, lock-guarded wrapper around `ollama.AsyncClient`.

    The lock is the single chokepoint enforcing 'one LLM at a time' across
    the whole backend process. Even if a stray coroutine bypasses the
    Supervisor queue, it still has to take this lock before talking to
    Ollama. When the requested model differs from the resident one, the
    previous model is unloaded via `keep_alive=0` before the new call.
    """

    def __init__(self, host: str, request_timeout_s: float) -> None:
        self._host = host
        self._timeout = request_timeout_s
        self._client = ollama.AsyncClient(host=host, timeout=request_timeout_s)
        self._lock = asyncio.Lock()
        self._active_model: str | None = None

    @property
    def active_model(self) -> str | None:
        return self._active_model

    async def health(self) -> bool:
        """Probe the Ollama daemon. Returns True if reachable, False otherwise."""

        try:
            async with httpx.AsyncClient(timeout=5.0) as probe:
                resp = await probe.get(f"{self._host}/api/tags")
                return resp.status_code == 200
        except (httpx.HTTPError, OSError) as exc:
            log.warning("ollama_health_check_failed", error=str(exc), host=self._host)
            return False

    async def list_models(self) -> list[str]:
        """Return the model tags currently pulled into the Ollama daemon."""

        try:
            payload = await self._client.list()
        except (ollama.ResponseError, httpx.HTTPError) as exc:
            raise OllamaError(f"failed to list models: {exc}") from exc

        models = payload.get("models", []) if isinstance(payload, dict) else []
        return [m.get("name", "") for m in models if m.get("name")]

    async def unload_active(self) -> None:
        """Explicitly unload the currently resident model, if any."""

        if not self._active_model:
            return
        model = self._active_model
        try:
            await self._client.generate(model=model, prompt="", keep_alive=0)
            log.info("ollama_model_unloaded", model=model)
        except (ollama.ResponseError, httpx.HTTPError) as exc:
            log.warning("ollama_unload_failed", model=model, error=str(exc))
        finally:
            self._active_model = None

    async def chat(
        self,
        *,
        model: str,
        messages: list[dict[str, str]],
        temperature: float = 0.2,
        max_tokens: int | None = None,
    ) -> ChatResult:
        """Non-streaming chat completion. Returns a normalised ChatResult."""

        options: dict[str, Any] = {"temperature": temperature}
        if max_tokens is not None:
            options["num_predict"] = max_tokens

        async with self._lock:
            await self._ensure_model(model)
            log.info(
                "ollama_chat_start",
                model=model,
                message_count=len(messages),
                temperature=temperature,
            )
            try:
                response = await self._client.chat(
                    model=model,
                    messages=messages,
                    stream=False,
                    options=options,
                )
            except (ollama.ResponseError, httpx.HTTPError) as exc:
                raise OllamaError(f"chat call failed for model={model}: {exc}") from exc

            content = response.get("message", {}).get("content", "")
            prompt_tokens = int(response.get("prompt_eval_count", 0) or 0)
            completion_tokens = int(response.get("eval_count", 0) or 0)
            total_ns = int(response.get("total_duration", 0) or 0)
            log.info(
                "ollama_chat_done",
                model=model,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                duration_ms=round(total_ns / 1_000_000, 2),
            )
            return ChatResult(
                model=model,
                content=content,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_duration_ms=total_ns / 1_000_000,
            )

    async def stream_chat(
        self,
        *,
        model: str,
        messages: list[dict[str, str]],
        temperature: float = 0.2,
    ) -> AsyncIterator[str]:
        """Streaming chat completion. Yields content chunks as they arrive.

        The lock is held for the entire stream so a second agent call cannot
        start mid-stream and pull a different model into VRAM.
        """

        options = {"temperature": temperature}

        async with self._lock:
            await self._ensure_model(model)
            log.info("ollama_stream_start", model=model, message_count=len(messages))
            try:
                stream = await self._client.chat(
                    model=model,
                    messages=messages,
                    stream=True,
                    options=options,
                )
                async for part in stream:
                    chunk = part.get("message", {}).get("content", "")
                    if chunk:
                        yield chunk
            except (ollama.ResponseError, httpx.HTTPError) as exc:
                raise OllamaError(f"stream call failed for model={model}: {exc}") from exc
            log.info("ollama_stream_done", model=model)

    async def _ensure_model(self, model: str) -> None:
        """Swap the resident model if the requested one differs."""

        if self._active_model == model:
            return
        if self._active_model is not None:
            await self._unload_locked(self._active_model)
        self._active_model = model

    async def _unload_locked(self, model: str) -> None:
        """Inner unload that assumes the lock is already held."""

        try:
            await self._client.generate(model=model, prompt="", keep_alive=0)
            log.info("ollama_model_unloaded", model=model, reason="swap")
        except (ollama.ResponseError, httpx.HTTPError) as exc:
            log.warning("ollama_unload_failed", model=model, error=str(exc))


_client_singleton: OllamaClient | None = None


def get_ollama_client() -> OllamaClient:
    """Return the process-wide OllamaClient singleton."""

    global _client_singleton
    if _client_singleton is None:
        settings = get_settings()
        _client_singleton = OllamaClient(
            host=settings.ollama_host,
            request_timeout_s=settings.ollama_request_timeout_s,
        )
    return _client_singleton
