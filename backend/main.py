"""FastAPI entrypoint for the AgentForge backend.

Wires every Phase 1 component together:
  - .env loaded into AgentForgeSettings
  - structlog JSON logging
  - JSON task store (persistent)
  - Chroma memory store (persistent + flushable, optional)
  - Ollama client singleton
  - Supervisor with asyncio.Queue dispatcher (sequential)
  - REST: POST /api/task, GET /api/tasks, POST /api/approve/{task_id},
          POST /api/memory/flush, GET /api/metrics, GET /api/config
  - WebSocket: /ws streaming all AgentEvents

pip-audit runs once at startup in a background task (non-blocking, non-fatal).
"""

from __future__ import annotations

import asyncio
import contextlib
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from starlette.responses import JSONResponse

from backend.agents.registry import register_all
from backend.config import AgentForgeSettings, get_settings
from backend.events import AgentEvent, EventBroker, get_event_broker
from backend.memory.chroma_store import ChromaMemoryStore
from backend.memory.json_store import JSONTaskStore
from backend.supervisor import DEFAULT_PIPELINE, Supervisor
from backend.utils.logging_config import configure_logging, get_logger
from backend.utils.metrics import collect as collect_metrics
from backend.utils.metrics import shutdown_nvml
from backend.utils.ollama_client import get_ollama_client
from backend.utils.workspace_manager import get_workspace_manager

METRICS_BROADCAST_INTERVAL_S = 2.0

configure_logging()
log = get_logger(__name__)


# ---- Request / response schemas --------------------------------------------


class TaskSubmission(BaseModel):
    description: str = Field(min_length=1, max_length=8000)
    project: str = Field(default="default", min_length=1, max_length=128)
    pipeline: list[str] | None = None


class ApprovalRequest(BaseModel):
    action: Literal["approve", "reject"]
    confirmation: str | None = None
    reason: str | None = None


# ---- Lifespan --------------------------------------------------------------


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Init persistent stores + supervisor; tear them down on shutdown."""

    settings = get_settings()
    log.info(
        "backend_starting",
        dry_run=settings.dry_run,
        bind=f"{settings.bind_host}:{settings.bind_port}",
        chroma_enabled=settings.enable_chroma,
        max_retries=settings.max_retries,
        reasoning_style=settings.reasoning_style,
        security_tier=settings.security_tier,
    )

    broker = get_event_broker()
    task_store = JSONTaskStore(path=settings.task_log_path)
    await task_store.load()

    chroma = ChromaMemoryStore(path=settings.chroma_path, enabled=settings.enable_chroma)
    await chroma.initialise()

    supervisor = Supervisor(broker=broker, task_store=task_store, chroma=chroma, settings=settings)
    registered = register_all(supervisor)
    await supervisor.start()

    # Probe Ollama once at startup so the dashboard can warn early.
    ollama_ok = await get_ollama_client().health()
    if not ollama_ok:
        log.warning("ollama_unreachable_at_startup", host=settings.ollama_host)

    # pip-audit runs in the background -- non-blocking, non-fatal.
    audit_task: asyncio.Task[None] | None = None
    if settings.run_pip_audit_on_startup:
        audit_task = asyncio.create_task(_run_pip_audit(), name="pip-audit")

    # Workspace manager: ensure the sandbox root exists and broadcast the
    # initial empty tree so the dashboard's Workspace panel renders on load.
    workspace = get_workspace_manager()
    await workspace.broadcast_tree()

    # Push system metrics over the event stream every ~2s. Complements the
    # /api/metrics REST endpoint -- dashboards can rely on push and skip polling.
    metrics_task = asyncio.create_task(
        _broadcast_metrics(broker, supervisor, settings),
        name="metrics-broadcaster",
    )

    app.state.settings = settings
    app.state.broker = broker
    app.state.task_store = task_store
    app.state.chroma = chroma
    app.state.supervisor = supervisor
    app.state.workspace = workspace
    app.state.registered_agents = registered

    log.info("backend_ready", agents=registered, agent_count=len(registered))

    try:
        yield
    finally:
        log.info("backend_shutting_down")
        metrics_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await metrics_task
        if audit_task is not None and not audit_task.done():
            audit_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await audit_task
        await supervisor.stop()
        try:
            await get_ollama_client().unload_active()
        except Exception as exc:  # noqa: BLE001
            log.warning("ollama_shutdown_unload_failed", error=str(exc))
        shutdown_nvml()
        log.info("backend_stopped")


# ---- App ------------------------------------------------------------------

app = FastAPI(
    title="AgentForge",
    description="Autonomous multi-agent software engineering platform.",
    version="0.1.0",
    lifespan=lifespan,
)

_settings_for_cors = get_settings()
app.add_middleware(
    CORSMiddleware,
    allow_origins=_settings_for_cors.cors_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)


# ---- Helpers ---------------------------------------------------------------


def _settings() -> AgentForgeSettings:
    return getattr(app.state, "settings", get_settings())


def _broker() -> EventBroker:
    return getattr(app.state, "broker", get_event_broker())


# ---- REST endpoints --------------------------------------------------------


@app.get("/api/health")
async def health() -> dict[str, object]:
    """Liveness + readiness summary for the dashboard's status pill."""

    ollama_ok = await get_ollama_client().health()
    return {
        "status": "ok",
        "ollama_reachable": ollama_ok,
        "dry_run": _settings().dry_run,
        "registered_agents": getattr(app.state, "registered_agents", []),
    }


@app.get("/api/config")
async def config_view() -> dict[str, object]:
    """Expose the Phase 0 decisions the frontend needs to render correctly."""

    s = _settings()
    return {
        "dry_run": s.dry_run,
        "max_retries": s.max_retries,
        "reasoning_style": s.reasoning_style,
        "activity_feed_autoscroll": s.activity_feed_autoscroll,
        "approval_destructive_requires_typed": s.approval_destructive_requires_typed,
        "security_tier": s.security_tier,
        "chroma_enabled": s.enable_chroma,
        "git_auto_commit": s.git_auto_commit,
        "default_pipeline": DEFAULT_PIPELINE,
        "registered_agents": getattr(app.state, "registered_agents", []),
    }


@app.post("/api/task", status_code=202)
async def submit_task(body: TaskSubmission) -> dict[str, object]:
    """Enqueue a new pipeline. Returns the task_id immediately."""

    sup: Supervisor = app.state.supervisor
    if not sup.registered_agents():
        raise HTTPException(
            status_code=503,
            detail="No agents registered yet (Phase 2 wires the trio). Backend skeleton is up.",
        )
    try:
        task_id = await sup.enqueue(
            description=body.description,
            pipeline=body.pipeline,
            project=body.project,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"task_id": task_id, "status": "pending"}


@app.get("/api/tasks")
async def list_tasks() -> dict[str, object]:
    """Full task history, newest first."""

    store: JSONTaskStore = app.state.task_store
    records = await store.list_all()
    return {"tasks": [r.model_dump() for r in records]}


@app.get("/api/tasks/{task_id}")
async def get_task(task_id: str) -> dict[str, object]:
    store: JSONTaskStore = app.state.task_store
    record = await store.get(task_id)
    if record is None:
        raise HTTPException(status_code=404, detail="task not found")
    return record.model_dump()


@app.post("/api/approve/{task_id}")
async def approve_task(task_id: str, body: ApprovalRequest) -> dict[str, object]:
    """Approve or reject a paused task.

    Enforces Group D rule: destructive approvals require a typed
    confirmation string. The frontend marks tasks destructive via the
    task_needs_approval event; this endpoint validates it server-side.
    """

    sup: Supervisor = app.state.supervisor
    store: JSONTaskStore = app.state.task_store
    settings = _settings()

    record = await store.get(task_id)
    if record is None:
        raise HTTPException(status_code=404, detail="task not found")
    if record.status != "needs_approval":
        raise HTTPException(
            status_code=409,
            detail=f"task is not awaiting approval (status={record.status})",
        )

    if body.action == "approve":
        if settings.approval_destructive_requires_typed and _last_output_is_destructive(record):
            expected = {"yes", task_id}
            given = (body.confirmation or "").strip().lower()
            if given not in expected:
                raise HTTPException(
                    status_code=400,
                    detail="typed confirmation required for destructive approval ('yes' or the task_id)",
                )
        ok = await sup.approve(task_id)
        if not ok:
            raise HTTPException(status_code=409, detail="no waiter for that task; it may have moved on")
        return {"task_id": task_id, "status": "approved"}

    # reject
    ok = await sup.reject(task_id, reason=body.reason or "rejected by user")
    if not ok:
        raise HTTPException(status_code=409, detail="no waiter for that task; it may have moved on")
    return {"task_id": task_id, "status": "rejected"}


@app.post("/api/cancel/{task_id}")
async def cancel_task(task_id: str) -> dict[str, object]:
    """Stop a single task (running, queued, or paused at an approval gate)."""

    sup: Supervisor = app.state.supervisor
    store: JSONTaskStore = app.state.task_store

    record = await store.get(task_id)
    if record is None:
        raise HTTPException(status_code=404, detail="task not found")
    if record.status in {"completed", "failed", "rejected", "cancelled"}:
        raise HTTPException(
            status_code=409,
            detail=f"task already finished (status={record.status})",
        )

    cancelled = await sup.cancel_task(task_id)
    return {"task_id": task_id, "cancelled": cancelled}


@app.post("/api/cancel-all")
async def cancel_all() -> dict[str, object]:
    """Panic stop: cancel the running task and drain the queue."""

    sup: Supervisor = app.state.supervisor
    cancelled = await sup.cancel_all()
    return {"cancelled": cancelled}


@app.post("/api/memory/flush")
async def flush_memory() -> dict[str, object]:
    """Drop and recreate the Chroma collection (Group C escape hatch)."""

    chroma: ChromaMemoryStore = app.state.chroma
    if not chroma.enabled:
        return {"flushed": False, "reason": chroma.init_error or "chroma disabled"}
    ok = await chroma.flush()
    return {"flushed": ok}


@app.get("/api/metrics")
async def metrics() -> dict[str, object]:
    """CPU + RAM + GPU VRAM + supervisor state. Polled every 2s by the dashboard."""

    sup: Supervisor = app.state.supervisor
    snapshot = collect_metrics(
        active_agent=sup.active_agent,
        queue_depth=sup.queue_depth(),
        dry_run=_settings().dry_run,
    )
    return snapshot.to_dict()


# ---- WebSocket ------------------------------------------------------------


@app.websocket("/ws")
async def ws_events(ws: WebSocket) -> None:
    """Stream every AgentEvent to one connected dashboard client."""

    await ws.accept()
    broker = _broker()
    sender: asyncio.Task[None] | None = None
    try:
        async def _pump() -> None:
            async for event in broker.subscribe():
                await ws.send_json(event.model_dump())

        sender = asyncio.create_task(_pump(), name="ws-sender")
        # Hold the connection open by waiting for client messages (or disconnect).
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        log.info("ws_client_disconnected")
    except Exception as exc:  # noqa: BLE001
        log.warning("ws_error", error=str(exc))
    finally:
        if sender is not None:
            sender.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await sender


# ---- Error handlers -------------------------------------------------------


@app.exception_handler(404)
async def not_found_handler(request, exc):  # noqa: ARG001
    return JSONResponse(status_code=404, content={"detail": "not found"})


# ---- Internal helpers -----------------------------------------------------


def _last_output_is_destructive(record) -> bool:
    """Mirror Supervisor._is_destructive over the persisted record."""

    if not record.outputs:
        return False
    artifacts = record.outputs[-1].get("artifacts", {})
    if not isinstance(artifacts, dict):
        return False
    return any(k in artifacts for k in {"files", "writes", "deletes", "shell", "commands", "migrations"})


async def _broadcast_metrics(
    broker: EventBroker,
    supervisor: Supervisor,
    settings: AgentForgeSettings,
) -> None:
    """Periodic ``metrics_tick`` publisher.

    Snapshots CPU/RAM/VRAM + supervisor state and pushes it onto the shared
    event broker. The dashboard subscribes to /ws and updates its System
    panel without ever polling /api/metrics. The REST endpoint stays for
    one-off checks and curl debugging.
    """

    while True:
        try:
            snapshot = collect_metrics(
                active_agent=supervisor.active_agent,
                queue_depth=supervisor.queue_depth(),
                dry_run=settings.dry_run,
            )
            await broker.publish(
                AgentEvent(kind="metrics_tick", payload=snapshot.to_dict())
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - never let metrics kill the app
            log.warning("metrics_broadcast_failed", error=str(exc))
        await asyncio.sleep(METRICS_BROADCAST_INTERVAL_S)


async def _run_pip_audit() -> None:
    """Run pip-audit against requirements.txt and log findings.

    Non-fatal: any failure (network blocked, tool missing, vulns found) is
    logged at WARNING and discarded. CLAUDE.md asks for pip-audit on startup;
    this satisfies that without coupling boot to network availability.
    """

    try:
        proc = await asyncio.create_subprocess_exec(
            "pip-audit",
            "-r",
            "backend/requirements.txt",
            "--strict",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        log.warning("pip_audit_not_installed", hint="pip install pip-audit")
        return

    stdout, stderr = await proc.communicate()
    if proc.returncode == 0:
        log.info("pip_audit_clean")
        return
    log.warning(
        "pip_audit_findings",
        returncode=proc.returncode,
        stdout=stdout.decode(errors="replace").strip()[:4000],
        stderr=stderr.decode(errors="replace").strip()[:2000],
    )
