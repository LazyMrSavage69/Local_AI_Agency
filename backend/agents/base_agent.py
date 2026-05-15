"""Base class for all AgentForge agents.

Defines the mandatory I/O contract (AgentTask / AgentOutput) and the retry
policy chosen in PROMPT.md Phase 0 Group B: hybrid 2-auto-retries-then-pause
with step-by-step reasoning. Subclasses implement three small hooks
(system_prompt, build_user_message, parse_response) and inherit the full
retry, error-injection, and event-emission machinery for free.

The reasoning trace is always populated as numbered thought steps when the
`reasoning_style` setting is "step_by_step" (the configured default for this
build); the parser extracts everything before the JSON artifact block into
the AgentOutput.reasoning field.
"""

from __future__ import annotations

import abc
import json
import re
import time
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, Field, ValidationError

from backend.config import AgentForgeSettings, get_settings
from backend.events import AgentEvent, EventBroker, get_event_broker
from backend.utils.logging_config import get_logger
from backend.utils.ollama_client import OllamaClient, OllamaError, get_ollama_client

log = get_logger(__name__)


AgentStatus = Literal["success", "failure", "needs_approval"]


# --- Pydantic I/O contract (CLAUDE.md, mandatory) ----------------------------


class AgentTask(BaseModel):
    """Input contract for every agent invocation."""

    task_id: str
    agent_id: str
    instruction: str
    context: dict[str, Any] = Field(default_factory=dict)
    previous_outputs: list[dict[str, Any]] = Field(default_factory=list)


class AgentOutput(BaseModel):
    """Output contract for every agent invocation."""

    task_id: str
    agent_id: str
    status: AgentStatus
    artifacts: dict[str, Any] = Field(default_factory=dict)
    reasoning: str = ""
    next_suggested_agent: str | None = None


# --- Exceptions --------------------------------------------------------------


class AgentParseError(ValueError):
    """Raised when an LLM response cannot be parsed into a valid artifact."""


class AgentLLMError(RuntimeError):
    """Raised when the underlying LLM call fails (transport / daemon errors)."""


# --- BaseAgent ---------------------------------------------------------------


class BaseAgent(abc.ABC):
    """Abstract agent.

    Subclasses MUST set the class variable agent_id and implement
    system_prompt(), build_user_message(task), and parse_response(content,
    task). The Ollama model tag is set per-instance (from settings) so the
    runtime model picks can change without redefining the class.
    """

    agent_id: ClassVar[str]
    description: ClassVar[str] = ""
    temperature: ClassVar[float] = 0.2

    def __init__(
        self,
        *,
        model: str,
        ollama: OllamaClient | None = None,
        broker: EventBroker | None = None,
        settings: AgentForgeSettings | None = None,
    ) -> None:
        self.model = model
        self.ollama = ollama or get_ollama_client()
        self.broker = broker or get_event_broker()
        self.settings = settings or get_settings()

    # ---- Required hooks ---------------------------------------------------

    @abc.abstractmethod
    def system_prompt(self) -> str:
        """Return the static system prompt describing this agent's role."""

    @abc.abstractmethod
    def build_user_message(self, task: AgentTask) -> str:
        """Render the task into the first user-turn content for the LLM."""

    @abc.abstractmethod
    def parse_response(self, content: str, task: AgentTask) -> AgentOutput:
        """Parse raw LLM text into a valid AgentOutput.

        Implementations should raise AgentParseError when the content fails
        validation (missing JSON block, malformed schema, etc.). The base
        execute() loop catches that exception and triggers a retry.
        """

    # ---- Public entrypoint ------------------------------------------------

    async def execute(self, task: AgentTask) -> AgentOutput:
        """Run the agent with retry-or-pause policy.

        Sequence:
          1. Build chat messages (system + user, optionally injecting previous
             error context on retries).
          2. Call the Ollama client.
          3. Parse the response into an AgentOutput.
          4. If parsing fails or the agent reports status=failure, retry up
             to settings.max_retries times with the failure reason injected.
          5. After exhausting retries, return status=needs_approval with the
             full attempt history attached.
        """

        attempts: list[dict[str, Any]] = []
        last_error: str | None = None
        max_attempts = self.settings.max_retries + 1

        for attempt_idx in range(max_attempts):
            attempt_num = attempt_idx + 1
            await self._emit(
                task,
                "task_started" if attempt_idx == 0 else "agent_retry",
                {"attempt": attempt_num, "max_attempts": max_attempts, "model": self.model},
            )

            messages = self._build_messages(task, prior_error=last_error, attempt=attempt_num)
            t0 = time.perf_counter()
            try:
                content = await self._stream_and_collect(task, messages)
            except OllamaError as exc:
                last_error = f"LLM transport error: {exc}"
                attempts.append({"attempt": attempt_num, "error": last_error, "content": None})
                await self._emit(
                    task,
                    "agent_attempt_failed",
                    {"attempt": attempt_num, "error": last_error, "phase": "transport"},
                )
                continue

            elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)

            try:
                output = self.parse_response(content, task)
            except AgentParseError as exc:
                last_error = f"parse error: {exc}"
                attempts.append(
                    {
                        "attempt": attempt_num,
                        "error": last_error,
                        "content": content,
                        "duration_ms": elapsed_ms,
                    }
                )
                await self._emit(
                    task,
                    "agent_attempt_failed",
                    {"attempt": attempt_num, "error": last_error, "phase": "parse"},
                )
                continue
            except ValidationError as exc:
                last_error = f"schema validation error: {exc}"
                attempts.append(
                    {
                        "attempt": attempt_num,
                        "error": last_error,
                        "content": content,
                        "duration_ms": elapsed_ms,
                    }
                )
                await self._emit(
                    task,
                    "agent_attempt_failed",
                    {"attempt": attempt_num, "error": last_error, "phase": "schema"},
                )
                continue

            attempts.append(
                {
                    "attempt": attempt_num,
                    "status": output.status,
                    "duration_ms": elapsed_ms,
                    "content_chars": len(content),
                }
            )

            if output.status == "success":
                await self._emit(
                    task,
                    "agent_completed",
                    {
                        "attempts": attempts,
                        "duration_ms": elapsed_ms,
                        "next_suggested_agent": output.next_suggested_agent,
                    },
                )
                return output

            # status == "failure" or "needs_approval": treat as retryable
            # unless we're out of attempts.
            last_error = output.reasoning or "agent reported failure with no reason"
            await self._emit(
                task,
                "agent_attempt_failed",
                {"attempt": attempt_num, "error": last_error, "phase": "self_reported"},
            )

        # All attempts exhausted -> escalate to Approval Panel.
        return self._build_needs_approval(task, attempts, last_error)

    # ---- Helpers ----------------------------------------------------------

    def _build_messages(
        self,
        task: AgentTask,
        *,
        prior_error: str | None,
        attempt: int,
    ) -> list[dict[str, str]]:
        """Assemble the chat history for one LLM call."""

        system = self.system_prompt() + "\n\n" + self._reasoning_directive()
        user = self.build_user_message(task)
        messages: list[dict[str, str]] = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        if prior_error and attempt > 1:
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"Your previous attempt (#{attempt - 1}) failed with: {prior_error}\n"
                        "Produce a corrected response that addresses this failure. "
                        "Preserve the required output format exactly."
                    ),
                }
            )
        return messages

    def _reasoning_directive(self) -> str:
        """Return the reasoning-style directive appended to the system prompt."""

        if self.settings.reasoning_style == "step_by_step":
            return (
                "REASONING DIRECTIVE: Before producing the JSON artifact, write a "
                "section titled `Reasoning:` containing numbered thought steps "
                "(1., 2., 3., ...) that walk through how you arrived at the "
                "answer. Then output the artifact inside a fenced ```json code "
                "block. Nothing should appear after the closing ``` fence."
            )
        return (
            "REASONING DIRECTIVE: Produce the artifact directly inside a fenced "
            "```json code block. A brief one-line summary may precede the block. "
            "Nothing should appear after the closing ``` fence."
        )

    def _build_needs_approval(
        self,
        task: AgentTask,
        attempts: list[dict[str, Any]],
        last_error: str | None,
    ) -> AgentOutput:
        """Construct the escalation output sent to the Approval Panel."""

        reasoning = (
            f"Agent {self.agent_id} exhausted {len(attempts)} attempts and is "
            f"escalating to the Approval Panel. Last error: {last_error or 'unknown'}."
        )
        output = AgentOutput(
            task_id=task.task_id,
            agent_id=self.agent_id,
            status="needs_approval",
            artifacts={"attempts": attempts, "last_error": last_error},
            reasoning=reasoning,
            next_suggested_agent=None,
        )
        # Fire-and-forget the approval event; the supervisor will also persist
        # the state, but emitting here means the dashboard sees it instantly.
        return output

    async def _emit(self, task: AgentTask, kind: str, payload: dict[str, Any]) -> None:
        await self.broker.publish(
            AgentEvent(
                kind=kind,  # type: ignore[arg-type]
                task_id=task.task_id,
                agent_id=self.agent_id,
                payload=payload,
            )
        )

    # ---- Streaming -------------------------------------------------------

    # Batch the streamed tokens before publishing each event. Ollama yields
    # one token per chunk; emitting an event per token would saturate the
    # broker's 1024-slot queue. We flush every ~80 chars OR every ~250ms
    # whichever comes first, which keeps the dashboard's typewriter feel
    # without overflowing slow subscribers.
    _STREAM_BATCH_CHARS: ClassVar[int] = 80
    _STREAM_BATCH_MS: ClassVar[float] = 250.0

    async def _stream_and_collect(
        self,
        task: AgentTask,
        messages: list[dict[str, str]],
    ) -> str:
        """Stream the LLM response and emit live reasoning chunks.

        Returns the fully-accumulated content string. Each batch of tokens
        is published as an ``agent_reasoning_chunk`` event so the dashboard
        feed renders text as it arrives instead of waiting for the whole
        response. Cancellation propagates through asyncio normally -- the
        Supervisor's pipeline.cancel() reaches the underlying httpx stream.
        """

        full_parts: list[str] = []
        buffer: list[str] = []
        buffer_chars = 0
        last_flush = time.perf_counter()
        prefix = "[DRY RUN] " if self.settings.dry_run else ""

        async def flush() -> None:
            nonlocal buffer, buffer_chars, last_flush
            if not buffer:
                return
            text = "".join(buffer)
            await self.broker.publish(
                AgentEvent(
                    kind="agent_reasoning_chunk",
                    task_id=task.task_id,
                    agent_id=self.agent_id,
                    payload={
                        "content": prefix + text,
                        "dry_run": self.settings.dry_run,
                        "streaming": True,
                    },
                )
            )
            buffer = []
            buffer_chars = 0
            last_flush = time.perf_counter()

        async for chunk in self.ollama.stream_chat(
            model=self.model,
            messages=messages,
            temperature=self.temperature,
        ):
            if not chunk:
                continue
            full_parts.append(chunk)
            buffer.append(chunk)
            buffer_chars += len(chunk)
            elapsed_since_flush_ms = (time.perf_counter() - last_flush) * 1000
            if (
                buffer_chars >= self._STREAM_BATCH_CHARS
                or elapsed_since_flush_ms >= self._STREAM_BATCH_MS
            ):
                await flush()

        await flush()
        return "".join(full_parts)

    # ---- Static parsing helpers reused by subclasses ----------------------

    _JSON_BLOCK_RE: ClassVar[re.Pattern[str]] = re.compile(
        r"```(?:json)?\s*\n(?P<body>.*?)\n```",
        re.DOTALL | re.IGNORECASE,
    )

    @classmethod
    def extract_json_block(cls, content: str) -> dict[str, Any]:
        """Pull the first fenced JSON block out of an LLM response.

        Smaller models (qwen2.5-coder:3b, etc.) routinely produce JSON
        with literal newlines, tabs, or stray trailing text inside string
        values. We do three repair passes before giving up:

          1. Strict ``json.loads`` on the raw block.
          2. ``json.loads`` after escaping bare control characters that
             appear inside string values (the "Invalid control character"
             error path).
          3. Strict ``json.loads`` on the largest balanced ``{...}`` span,
             with the same control-char repair applied. Catches cases
             where the model added prose after the closing ``}``.

        Raises AgentParseError when every pass fails.
        """

        match = cls._JSON_BLOCK_RE.search(content)
        if match is not None:
            body = match.group("body")
        else:
            # No fence: take the largest balanced object span.
            body = cls._extract_balanced_object(content)
            if body is None:
                raise AgentParseError("no JSON object found in response")

        last_error: json.JSONDecodeError | None = None
        for candidate in cls._json_repair_candidates(body):
            try:
                parsed = json.loads(candidate)
            except json.JSONDecodeError as exc:
                last_error = exc
                continue
            if not isinstance(parsed, dict):
                raise AgentParseError("JSON root must be an object")
            return parsed

        # Final fallback: try the balanced-span variant one more time even
        # when the fenced block looked promising. Models sometimes truncate
        # the closing fence and we still want to recover the object.
        balanced = cls._extract_balanced_object(content)
        if balanced is not None and balanced != body:
            for candidate in cls._json_repair_candidates(balanced):
                try:
                    parsed = json.loads(candidate)
                except json.JSONDecodeError as exc:
                    last_error = exc
                    continue
                if not isinstance(parsed, dict):
                    raise AgentParseError("JSON root must be an object")
                return parsed

        msg = str(last_error) if last_error else "unknown decode failure"
        raise AgentParseError(f"JSON decode failed: {msg}")

    @staticmethod
    def _extract_balanced_object(content: str) -> str | None:
        """Return the substring spanning the first balanced ``{...}`` group.

        Tracks brace depth and skips over string literals so braces inside
        strings don't confuse the count. Returns None if no balanced object
        can be found.
        """

        start = content.find("{")
        if start == -1:
            return None
        depth = 0
        in_string = False
        escape = False
        for i in range(start, len(content)):
            ch = content[i]
            if in_string:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_string = False
                continue
            if ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return content[start : i + 1]
        return None

    @classmethod
    def _json_repair_candidates(cls, body: str) -> list[str]:
        """Yield successively-more-aggressive repaired versions of ``body``."""

        candidates: list[str] = [body]
        repaired = cls._escape_string_control_chars(body)
        if repaired != body:
            candidates.append(repaired)
        return candidates

    @staticmethod
    def _escape_string_control_chars(body: str) -> str:
        """Escape raw newlines/tabs/control chars that appear inside JSON strings.

        The 3B model frequently emits something like ``"code": "def f():\n
        return 1\n"`` with literal newlines, which the strict JSON parser
        rejects. We walk the buffer, tracking whether we're inside a string,
        and replace any U+0000..U+001F characters with their JSON-legal
        escape sequences (``\\n``, ``\\t``, ``\\r``, or ``\\u00xx``).
        """

        out: list[str] = []
        in_string = False
        escape = False
        for ch in body:
            if in_string:
                if escape:
                    out.append(ch)
                    escape = False
                    continue
                if ch == "\\":
                    out.append(ch)
                    escape = True
                    continue
                if ch == '"':
                    out.append(ch)
                    in_string = False
                    continue
                code = ord(ch)
                if code < 0x20:
                    if ch == "\n":
                        out.append("\\n")
                    elif ch == "\r":
                        out.append("\\r")
                    elif ch == "\t":
                        out.append("\\t")
                    elif ch == "\b":
                        out.append("\\b")
                    elif ch == "\f":
                        out.append("\\f")
                    else:
                        out.append(f"\\u{code:04x}")
                    continue
                out.append(ch)
                continue
            if ch == '"':
                in_string = True
            out.append(ch)
        return "".join(out)

    @classmethod
    def _extract_reasoning(cls, content: str) -> str:
        """Pull the reasoning section out of the response (everything before the JSON fence)."""

        match = cls._JSON_BLOCK_RE.search(content)
        if not match:
            return content.strip()
        prefix = content[: match.start()].strip()
        # Drop a leading "Reasoning:" header if present.
        prefix = re.sub(r"^reasoning\s*:\s*", "", prefix, flags=re.IGNORECASE)
        return prefix.strip()
