"""Supervisor: the orchestrator that turns user tasks into agent pipelines.

Hard rules (from CLAUDE.md):
  - One LLM call at a time. The OllamaClient lock already enforces this, but
    the Supervisor's single worker coroutine reinforces it -- pipelines run
    serially, never in parallel, and a pipeline never overlaps another.
  - Human approval gates. When any agent in a pipeline returns
    status=needs_approval, the worker blocks on an asyncio.Event until the
    REST layer calls approve()/reject(). On reject() the pipeline aborts.
  - Structured logging + event broadcast. Every state transition is logged
    via structlog and published to the EventBroker for the dashboard.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from typing import Any

from backend.agents.base_agent import AgentOutput, AgentTask, BaseAgent
from backend.config import AgentForgeSettings, get_settings
from backend.events import AgentEvent, EventBroker, get_event_broker
from backend.memory.chroma_store import ChromaMemoryStore
from backend.memory.json_store import JSONTaskStore, TaskRecord
from backend.utils.logging_config import get_logger
from backend.utils.workspace_manager import (
    WorkspaceError,
    WorkspaceManager,
    get_workspace_manager,
)

log = get_logger(__name__)


# ---- Default pipeline for the Todo app demo target (Group A) ---------------

DEFAULT_PIPELINE: list[str] = ["architect", "backend_dev", "security_auditor"]


@dataclass(slots=True)
class _ApprovalWaiter:
    """Internal handle for tasks paused at an approval gate."""

    event: asyncio.Event
    decision: dict[str, Any] = field(default_factory=dict)
    agent_id: str = ""
    output: AgentOutput | None = None


@dataclass(slots=True)
class _PipelineJob:
    """A single queued unit of work the Supervisor will run end-to-end."""

    task_id: str
    description: str
    pipeline: list[str]


class Supervisor:
    """Single-worker pipeline executor.

    Public API mirrors the REST routes in main.py:
      - enqueue(description, pipeline?) -> task_id
      - approve(task_id), reject(task_id, reason)
      - get_status() -> dict for /api/metrics

    Lifecycle: caller must `await supervisor.start()` once at app startup and
    `await supervisor.stop()` on shutdown.
    """

    def __init__(
        self,
        *,
        broker: EventBroker,
        task_store: JSONTaskStore,
        chroma: ChromaMemoryStore | None,
        settings: AgentForgeSettings | None = None,
        workspace: WorkspaceManager | None = None,
    ) -> None:
        self.broker = broker
        self.task_store = task_store
        self.chroma = chroma
        self.settings = settings or get_settings()
        # Workspace manager is shared process-wide. It enforces the sandbox
        # root, validates .py/.json before writing, and emits workspace_change
        # events so the dashboard's Workspace tree updates live.
        self.workspace = workspace or get_workspace_manager()

        self._agents: dict[str, BaseAgent] = {}
        self._queue: asyncio.Queue[_PipelineJob] = asyncio.Queue()
        self._waiters: dict[str, _ApprovalWaiter] = {}
        self._active_agent: str | None = None
        self._active_task: str | None = None
        self._worker: asyncio.Task[None] | None = None
        self._running = False
        # Per-task cancellation primitives. ``_cancelled`` tracks the *set*
        # of task ids that have been signalled to stop -- used so a queued
        # job that gets cancelled before we ever start running it gets
        # short-circuited. ``_active_pipeline`` is the asyncio.Task wrapping
        # the currently-running pipeline; cancel_task() cancels it directly
        # so the in-flight LLM call is aborted promptly.
        self._cancelled: set[str] = set()
        self._active_pipeline: asyncio.Task[None] | None = None

    # ---- Public introspection ---------------------------------------------

    @property
    def active_agent(self) -> str | None:
        return self._active_agent

    @property
    def active_task(self) -> str | None:
        return self._active_task

    def queue_depth(self) -> int:
        return self._queue.qsize()

    def registered_agents(self) -> list[str]:
        return sorted(self._agents.keys())

    # ---- Registration & lifecycle ----------------------------------------

    def register_agent(self, agent: BaseAgent) -> None:
        """Bind an agent instance into the registry by its agent_id."""

        self._agents[agent.agent_id] = agent
        log.info("agent_registered", agent_id=agent.agent_id, model=agent.model)

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._worker = asyncio.create_task(self._run_worker(), name="supervisor-worker")
        log.info("supervisor_started", agents=self.registered_agents())

    async def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        if self._worker is not None:
            self._worker.cancel()
            try:
                await self._worker
            except asyncio.CancelledError:
                pass
            self._worker = None
        log.info("supervisor_stopped")

    # ---- Submission --------------------------------------------------------

    async def enqueue(
        self,
        *,
        description: str,
        pipeline: list[str] | None = None,
        project: str = "default",
    ) -> str:
        """Persist a new pipeline job, broadcast it, and queue it for execution."""

        pipeline = pipeline or list(DEFAULT_PIPELINE)
        missing = [aid for aid in pipeline if aid not in self._agents]
        if missing:
            raise ValueError(f"pipeline references unregistered agents: {missing}")

        task_id = str(uuid.uuid4())
        record = TaskRecord(
            task_id=task_id,
            project=project,
            description=description,
            pipeline=pipeline,
            status="pending",
        )
        await self.task_store.upsert(record)
        await self.broker.publish(
            AgentEvent(
                kind="task_enqueued",
                task_id=task_id,
                payload={"description": description, "pipeline": pipeline, "project": project},
            )
        )
        await self._queue.put(_PipelineJob(task_id=task_id, description=description, pipeline=pipeline))
        log.info("task_enqueued", task_id=task_id, pipeline=pipeline)
        return task_id

    # ---- Approval gates ----------------------------------------------------

    async def approve(self, task_id: str) -> bool:
        """Resume a paused pipeline. Returns True if a waiter existed."""

        waiter = self._waiters.get(task_id)
        if waiter is None:
            return False
        waiter.decision = {"approved": True}
        waiter.event.set()
        await self.task_store.patch(task_id, status="approved")
        await self.broker.publish(
            AgentEvent(kind="task_approved", task_id=task_id, agent_id=waiter.agent_id, payload={})
        )
        return True

    async def reject(self, task_id: str, reason: str) -> bool:
        """Reject a paused pipeline. Returns True if a waiter existed."""

        waiter = self._waiters.get(task_id)
        if waiter is None:
            return False
        waiter.decision = {"approved": False, "reason": reason}
        waiter.event.set()
        await self.task_store.patch(task_id, status="rejected", rejection_reason=reason)
        await self.broker.publish(
            AgentEvent(
                kind="task_rejected",
                task_id=task_id,
                agent_id=waiter.agent_id,
                payload={"reason": reason},
            )
        )
        return True

    # ---- Cancellation -----------------------------------------------------

    async def cancel_task(self, task_id: str, *, reason: str = "cancelled by user") -> bool:
        """Cancel a running, queued, or paused task.

        Resolution order:
          1. If the task is currently running, cancel its asyncio.Task --
             this aborts the in-flight LLM call so VRAM frees immediately.
          2. If it's blocked at an approval gate, release the waiter with
             a reject decision so the pipeline aborts cleanly.
          3. If it's still in the queue, mark it cancelled; the worker
             skips it when it dequeues.

        Returns True if a transition was applied. Idempotent: cancelling an
        already-finished task is a no-op and returns False.
        """

        record = await self.task_store.get(task_id)
        if record is None:
            return False
        if record.status in {"completed", "failed", "rejected", "cancelled"}:
            return False

        self._cancelled.add(task_id)

        # Approval gate: unblock the waiter as a rejection so the pipeline
        # exits its for-loop in _execute_pipeline.
        waiter = self._waiters.get(task_id)
        if waiter is not None:
            waiter.decision = {"approved": False, "reason": reason}
            waiter.event.set()

        # Currently running pipeline: cancel the asyncio task directly.
        # _execute_pipeline catches CancelledError, marks the record, and
        # publishes the task_cancelled event before re-raising.
        if self._active_task == task_id and self._active_pipeline is not None:
            self._active_pipeline.cancel()
            log.info("task_cancel_signalled", task_id=task_id, reason=reason)
            return True

        # Pending in queue: emit a cancellation now so the dashboard reflects
        # it immediately. The worker will see the entry in _cancelled when it
        # dequeues and skip the actual execution.
        await self.task_store.patch(task_id, status="cancelled", current_agent=None)
        await self.broker.publish(
            AgentEvent(kind="task_cancelled", task_id=task_id, payload={"reason": reason})
        )
        log.info("task_cancelled_pending", task_id=task_id, reason=reason)
        return True

    async def cancel_all(self, *, reason: str = "stop-all from dashboard") -> int:
        """Panic stop: cancel current + drain the queue.

        Returns the number of tasks cancelled (active + queued).
        """

        cancelled = 0
        # Snapshot the queue without blocking forever: pull until empty.
        pending: list[_PipelineJob] = []
        while True:
            try:
                pending.append(self._queue.get_nowait())
            except asyncio.QueueEmpty:
                break
            self._queue.task_done()

        for job in pending:
            await self.cancel_task(job.task_id, reason=reason)
            cancelled += 1

        if self._active_task is not None:
            if await self.cancel_task(self._active_task, reason=reason):
                cancelled += 1

        log.info("cancel_all_complete", cancelled=cancelled, reason=reason)
        return cancelled

    # ---- Worker loop -------------------------------------------------------

    async def _run_worker(self) -> None:
        """Drain the queue forever. One pipeline at a time."""

        while self._running:
            try:
                job = await self._queue.get()
            except asyncio.CancelledError:
                raise

            # Cancellation signalled before this job ever started running --
            # cancel_task() has already published task_cancelled and patched
            # the store, so we just skip the actual execution.
            if job.task_id in self._cancelled:
                self._cancelled.discard(job.task_id)
                self._queue.task_done()
                continue

            # Wrap the pipeline in a tracked Task so cancel_task() can reach
            # in and cancel the in-flight LLM call.
            self._active_pipeline = asyncio.create_task(
                self._execute_pipeline(job),
                name=f"pipeline-{job.task_id}",
            )
            try:
                await self._active_pipeline
            except asyncio.CancelledError:
                # Cancellation requested mid-pipeline. _execute_pipeline has
                # already marked the record and published task_cancelled, so
                # we just swallow it here and continue draining the queue.
                log.info("pipeline_cancelled", task_id=job.task_id)
            except Exception as exc:  # noqa: BLE001
                log.exception("pipeline_crashed", task_id=job.task_id, error=str(exc))
                await self.task_store.patch(job.task_id, status="failed")
                await self.broker.publish(
                    AgentEvent(
                        kind="task_failed",
                        task_id=job.task_id,
                        payload={"error": str(exc)},
                    )
                )
            finally:
                self._active_pipeline = None
                self._active_agent = None
                self._active_task = None
                self._cancelled.discard(job.task_id)
                self._queue.task_done()

    async def _execute_pipeline(self, job: _PipelineJob) -> None:
        """Walk a pipeline agent-by-agent, honouring approval gates.

        The pipeline is *mutable*: when the architect step finishes, we read
        its ``ADR.targets`` array and rewrite the remainder of the pipeline
        so only the relevant Developer agents (backend_dev and/or
        frontend_dev) run. This lets a single user submission like "a react
        fibonacci calculator" produce a frontend-only build without the
        backend agent generating dead Python.
        """

        self._active_task = job.task_id
        await self.task_store.patch(job.task_id, status="running")
        previous_outputs: list[dict[str, Any]] = []
        # Local mutable copy so we can rewrite later steps after the
        # Architect's output is known. Keep job.pipeline as the *originally
        # requested* shape for logging/auditability.
        pipeline: list[str] = list(job.pipeline)

        try:
            i = 0
            while i < len(pipeline):
                agent_id = pipeline[i]

                # Cancellation may be signalled between agent steps -- check
                # explicitly so we don't even start the next LLM call.
                if job.task_id in self._cancelled:
                    raise asyncio.CancelledError()

                if agent_id not in self._agents:
                    log.warning(
                        "pipeline_skipped_unknown_agent",
                        task_id=job.task_id,
                        agent_id=agent_id,
                    )
                    i += 1
                    continue

                agent = self._agents[agent_id]
                self._active_agent = agent_id
                await self.task_store.patch(
                    job.task_id, current_agent=agent_id, pipeline=pipeline
                )

                task = AgentTask(
                    task_id=job.task_id,
                    agent_id=agent_id,
                    instruction=job.description,
                    context={"project": "default", "dry_run": self.settings.dry_run},
                    previous_outputs=previous_outputs,
                )

                output = await agent.execute(task)
                previous_outputs.append(output.model_dump())
                await self._append_output(job.task_id, output)
                await self._persist_to_memory(job.description, output)
                await self._persist_artifacts(job.task_id, output)

                if output.status == "needs_approval":
                    continue_pipeline = await self._await_approval(job.task_id, output)
                    if not continue_pipeline:
                        log.info(
                            "pipeline_aborted_by_rejection",
                            task_id=job.task_id,
                            agent_id=agent_id,
                        )
                        if job.task_id in self._cancelled:
                            await self._mark_cancelled(job.task_id, "cancelled at approval gate")
                        return
                    # fall through to expansion / next step

                elif output.status == "failure":
                    log.warning(
                        "pipeline_aborted_by_failure",
                        task_id=job.task_id,
                        agent_id=agent_id,
                    )
                    await self.task_store.patch(job.task_id, status="failed")
                    await self.broker.publish(
                        AgentEvent(
                            kind="task_failed",
                            task_id=job.task_id,
                            agent_id=agent_id,
                            payload={"reasoning": output.reasoning},
                        )
                    )
                    return

                # Architect-driven dynamic expansion. Done after the agent
                # has run + persisted so previous_outputs already reflects
                # its ADR; the new dev agents will see it.
                if agent_id == "architect" and output.status == "success":
                    expanded = self._expand_after_architect(pipeline, i, output)
                    if expanded != pipeline:
                        pipeline = expanded
                        await self.task_store.patch(job.task_id, pipeline=pipeline)
                        await self.broker.publish(
                            AgentEvent(
                                kind="system",
                                task_id=job.task_id,
                                agent_id=agent_id,
                                payload={
                                    "message": "pipeline_expanded",
                                    "pipeline": pipeline,
                                    "targets": output.artifacts.get("targets", []),
                                },
                            )
                        )

                i += 1

            await self.task_store.patch(
                job.task_id, status="completed", current_agent=None, pipeline=pipeline
            )
            await self.broker.publish(
                AgentEvent(
                    kind="task_completed",
                    task_id=job.task_id,
                    payload={"pipeline": pipeline},
                )
            )
            log.info("pipeline_completed", task_id=job.task_id, pipeline=pipeline)
        except asyncio.CancelledError:
            # User hit Stop. Persist the new state + emit task_cancelled, then
            # re-raise so _run_worker observes cancellation and continues.
            await self._mark_cancelled(job.task_id, "cancelled by user")
            raise

    def _expand_after_architect(
        self,
        pipeline: list[str],
        architect_index: int,
        architect_output: AgentOutput,
    ) -> list[str]:
        """Rewrite the pipeline tail based on Architect-chosen targets.

        Inputs:
          - ``pipeline``: full list, with the architect step already executed.
          - ``architect_index``: position of the architect step in ``pipeline``.
          - ``architect_output``: the agent's AgentOutput; its ``artifacts``
            should expose ``targets`` (list of "backend"/"frontend").

        Returns a new list. Steps before+including the architect are kept
        untouched. Steps after are rebuilt: dev agents matching the chosen
        targets, then any non-dev steps that were already there (e.g. the
        ``security_auditor``) are preserved at the end.
        """

        targets_raw = (architect_output.artifacts or {}).get("targets")
        if not isinstance(targets_raw, list):
            return pipeline
        targets = {t for t in targets_raw if isinstance(t, str)}
        if not targets:
            return pipeline

        # Map target -> dev agent. Skip targets whose agent isn't registered
        # (lets a deployment opt out by simply not registering frontend_dev).
        target_to_agent = {"backend": "backend_dev", "frontend": "frontend_dev"}
        chosen_dev_agents = [
            target_to_agent[t]
            for t in ("backend", "frontend")
            if t in targets and target_to_agent[t] in self._agents
        ]
        if not chosen_dev_agents:
            return pipeline

        head = pipeline[: architect_index + 1]
        tail = pipeline[architect_index + 1 :]
        # Preserve any non-dev tail steps (e.g. security_auditor) after the
        # rewritten dev list, deduped.
        dev_agent_ids = {"backend_dev", "frontend_dev"}
        preserved_tail = [step for step in tail if step not in dev_agent_ids]
        new_pipeline = head + chosen_dev_agents + preserved_tail
        # Dedupe while preserving order.
        seen: set[str] = set()
        deduped: list[str] = []
        for step in new_pipeline:
            if step in seen:
                continue
            seen.add(step)
            deduped.append(step)
        return deduped

    async def _mark_cancelled(self, task_id: str, reason: str) -> None:
        """Persist + broadcast a cancellation transition. Idempotent."""

        record = await self.task_store.get(task_id)
        if record is not None and record.status == "cancelled":
            return
        await self.task_store.patch(
            task_id,
            status="cancelled",
            current_agent=None,
            rejection_reason=reason,
        )
        await self.broker.publish(
            AgentEvent(
                kind="task_cancelled",
                task_id=task_id,
                agent_id=self._active_agent,
                payload={"reason": reason},
            )
        )

    async def _await_approval(self, task_id: str, output: AgentOutput) -> bool:
        """Block until approve() or reject() is called for this task."""

        waiter = _ApprovalWaiter(event=asyncio.Event(), agent_id=output.agent_id, output=output)
        self._waiters[task_id] = waiter
        await self.task_store.patch(task_id, status="needs_approval")
        await self.broker.publish(
            AgentEvent(
                kind="task_needs_approval",
                task_id=task_id,
                agent_id=output.agent_id,
                payload={
                    "reasoning": output.reasoning,
                    "artifacts": output.artifacts,
                    "destructive": self._is_destructive(output),
                },
            )
        )
        try:
            await waiter.event.wait()
        finally:
            self._waiters.pop(task_id, None)
        return bool(waiter.decision.get("approved", False))

    @staticmethod
    def _is_destructive(output: AgentOutput) -> bool:
        """Heuristic: any artifact set that proposes file writes/deletes or shell."""

        artifacts = output.artifacts or {}
        if not isinstance(artifacts, dict):
            return False
        markers = {"files", "writes", "deletes", "shell", "commands", "migrations"}
        return any(k in artifacts for k in markers)

    async def _append_output(self, task_id: str, output: AgentOutput) -> None:
        record = await self.task_store.get(task_id)
        if record is None:
            return
        outputs = list(record.outputs) + [output.model_dump()]
        await self.task_store.patch(task_id, outputs=outputs)

    async def _persist_artifacts(self, task_id: str, output: AgentOutput) -> None:
        """Materialise an agent's ``artifacts.files`` list to disk.

        Each ``BaseAgent`` subclass is free to populate ``artifacts`` with
        whatever shape it wants, but by convention any file-producing agent
        emits ``files: [{path, content, language?}]``. We hand each entry
        to the WorkspaceManager which handles the sandbox check, syntax
        validation, and ``workspace_change``/``workspace_tree`` events.

        Failures are logged + broadcast as ``system`` events but never
        propagated -- a single broken file shouldn't abort an otherwise
        successful pipeline; the agent's retry loop already validated
        each file's syntax during ``parse_response``.
        """

        if output.status not in {"success", "needs_approval"}:
            return
        artifacts = output.artifacts or {}
        files = artifacts.get("files") if isinstance(artifacts, dict) else None
        if not isinstance(files, list) or not files:
            return

        for entry in files:
            if not isinstance(entry, dict):
                continue
            path = entry.get("path")
            content = entry.get("content")
            if not isinstance(path, str) or not isinstance(content, str):
                continue
            try:
                await self.workspace.write_file(
                    path,
                    content,
                    agent_id=output.agent_id,
                    task_id=task_id,
                )
            except WorkspaceError as exc:
                log.warning(
                    "workspace_write_skipped",
                    task_id=task_id,
                    agent_id=output.agent_id,
                    path=path,
                    error=str(exc),
                )
                await self.broker.publish(
                    AgentEvent(
                        kind="system",
                        task_id=task_id,
                        agent_id=output.agent_id,
                        payload={
                            "message": "workspace_write_skipped",
                            "path": path,
                            "error": str(exc),
                        },
                    )
                )

    async def _persist_to_memory(self, description: str, output: AgentOutput) -> None:
        """Mirror successful outputs into ChromaDB for future agent recall."""

        if self.chroma is None or not self.chroma.enabled:
            return
        if output.status != "success":
            return
        doc_id = f"{output.task_id}:{output.agent_id}"
        text = (
            f"Task description: {description}\n"
            f"Agent: {output.agent_id}\n"
            f"Reasoning: {output.reasoning}\n"
        )
        await self.chroma.remember(
            doc_id=doc_id,
            text=text,
            metadata={
                "task_id": output.task_id,
                "agent_id": output.agent_id,
                "status": output.status,
            },
        )
