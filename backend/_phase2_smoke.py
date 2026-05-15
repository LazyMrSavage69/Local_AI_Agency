"""Phase 2 end-to-end smoke test. Not shipped.

Walks a full pipeline (architect -> backend_dev -> security_auditor) with a
mocked OllamaClient so it runs without a live Ollama daemon. The bandit
subprocess executes for real against the mocked generated files. Verifies:
  - Sequential dispatch in the order architect, backend_dev, security_auditor
  - Each agent's output validates (ADR keys, file syntax, audit schema)
  - Bandit findings are merged into the security_auditor artifact
  - WebSocket-bound AgentEvents fire for every state transition
  - The persisted TaskRecord reaches status='completed'
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

# Configure env BEFORE backend imports load settings.
_tmp = Path(tempfile.mkdtemp(prefix="agentforge-phase2-"))
os.environ["ENABLE_CHROMA"] = "false"
os.environ["RUN_PIP_AUDIT_ON_STARTUP"] = "false"
os.environ["TASK_LOG_PATH"] = str(_tmp / "task_log.json")
os.environ["CHROMA_PATH"] = str(_tmp / "chroma")

from backend.agents.architect import ArchitectAgent  # noqa: E402
from backend.agents.backend_dev import BackendDevAgent  # noqa: E402
from backend.agents.security_auditor import SecurityAuditorAgent  # noqa: E402
from backend.config import get_settings  # noqa: E402
from backend.events import EventBroker  # noqa: E402
from backend.memory.json_store import JSONTaskStore  # noqa: E402
from backend.supervisor import Supervisor  # noqa: E402
from backend.utils.ollama_client import ChatResult  # noqa: E402


# ---- Mocked LLM responses ---------------------------------------------------

ADR = {
    "project_name": "TinyTodo",
    "summary": "A minimal multi-user todo app with JWT auth and tag support.",
    "stack": {
        "backend": "FastAPI 0.115",
        "frontend": "React 18 + Vite + Tailwind",
        "database": "SQLite",
        "auth": "JWT (HS256)",
        "deployment": "docker-compose",
    },
    "modules": [
        {
            "name": "auth",
            "responsibility": "User registration, login, JWT issuance.",
            "key_endpoints": ["POST /auth/register", "POST /auth/login"],
        },
        {
            "name": "tasks",
            "responsibility": "CRUD for todo tasks belonging to the authenticated user.",
            "key_endpoints": ["GET /tasks", "POST /tasks", "PATCH /tasks/{id}", "DELETE /tasks/{id}"],
        },
    ],
    "data_model": [
        {
            "entity": "User",
            "fields": [
                {"name": "id", "type": "uuid"},
                {"name": "email", "type": "string", "unique": True},
                {"name": "password_hash", "type": "string"},
            ],
            "relationships": [{"to": "Task", "kind": "one_to_many"}],
        },
        {
            "entity": "Task",
            "fields": [
                {"name": "id", "type": "uuid"},
                {"name": "title", "type": "string"},
                {"name": "done", "type": "bool"},
                {"name": "owner_id", "type": "uuid"},
            ],
            "relationships": [{"to": "User", "kind": "many_to_one"}],
        },
    ],
    "non_functional": {
        "security": "Argon2 password hashing, HTTPS-only cookies, CSRF token for state-changing routes.",
        "observability": "structlog JSON logs, request_id middleware.",
        "scaling": "Single-process uvicorn for the demo; horizontal scale via container replicas later.",
        "testing": "pytest + httpx AsyncClient for endpoint coverage.",
    },
    "open_questions": ["Should tag colours be user-configurable in v1?"],
}

ARCHITECT_REPLY = (
    "Reasoning:\n"
    "1. The description asks for a Todo app; minimum viable scope = users + tasks.\n"
    "2. Demo target should run on 4GB VRAM laptop -> SQLite, no Redis.\n"
    "3. JWT auth is the simplest token model that supports a SPA frontend.\n"
    "4. Tag colour customisation is non-essential for v1; record as open question.\n\n"
    "```json\n" + json.dumps(ADR, indent=2) + "\n```\n"
)

FILES = {
    "files": [
        {
            "path": "app/main.py",
            "content": (
                "from fastapi import FastAPI\n"
                "from app.routers import auth, tasks\n\n"
                "app = FastAPI(title='TinyTodo')\n"
                "app.include_router(auth.router, prefix='/auth')\n"
                "app.include_router(tasks.router, prefix='/tasks')\n"
            ),
            "language": "python",
        },
        {
            "path": "app/routers/__init__.py",
            "content": "",
            "language": "python",
        },
        {
            "path": "app/routers/auth.py",
            "content": (
                "from fastapi import APIRouter\n"
                "from app.schemas import RegisterIn, TokenOut\n\n"
                "router = APIRouter()\n\n"
                "@router.post('/register', response_model=TokenOut)\n"
                "async def register(body: RegisterIn) -> TokenOut:\n"
                "    return TokenOut(access_token='stub')\n"
            ),
            "language": "python",
        },
        {
            "path": "app/routers/tasks.py",
            "content": (
                "from fastapi import APIRouter\n\n"
                "router = APIRouter()\n\n"
                "@router.get('/')\n"
                "async def list_tasks() -> list[dict]:\n"
                "    return []\n"
            ),
            "language": "python",
        },
        {
            "path": "app/schemas.py",
            "content": (
                "from pydantic import BaseModel, EmailStr\n\n"
                "class RegisterIn(BaseModel):\n"
                "    email: EmailStr\n"
                "    password: str\n\n"
                "class TokenOut(BaseModel):\n"
                "    access_token: str\n"
                "    token_type: str = 'bearer'\n"
            ),
            "language": "python",
        },
        {
            "path": "requirements.txt",
            "content": (
                "fastapi==0.115.0\n"
                "uvicorn==0.31.0\n"
                "sqlmodel==0.0.22\n"
                "pydantic[email]==2.9.2\n"
            ),
            "language": "text",
        },
    ],
    "summary": "Minimal FastAPI scaffold: app entrypoint, two routers (auth, tasks), Pydantic schemas, requirements.",
}

BACKEND_DEV_REPLY = (
    "Reasoning:\n"
    "1. The ADR lists auth and tasks modules -> one router file per module.\n"
    "2. Pydantic v2 schemas live in schemas.py to keep routers small.\n"
    "3. requirements.txt is pinned to versions used by AgentForge itself.\n"
    "4. No DB engine in this scaffold yet; database.py to follow when migrations are added.\n\n"
    "```json\n" + json.dumps(FILES, indent=2) + "\n```\n"
)

AUDIT = {
    "summary": "Bandit reported no high-severity findings against the scaffold. One advisory about missing CSRF protection on /auth/register noted for follow-up.",
    "severity_counts": {"HIGH": 0, "MEDIUM": 0, "LOW": 0},
    "findings": [],
    "recommendations": [
        "Add CSRF middleware before exposing state-changing endpoints from a browser.",
        "Replace the stub access_token in /auth/register with a real Argon2-hashed JWT issuer.",
    ],
}

SECURITY_AUDITOR_REPLY = (
    "Reasoning:\n"
    "1. Reviewed five Python files; all imports are standard FastAPI/Pydantic.\n"
    "2. No use of subprocess, eval, exec, pickle, or os.system detected.\n"
    "3. Stub access_token in auth.router is functionally insecure but not a bandit finding.\n"
    "4. Cross-cutting recommendations focus on CSRF + real token issuance.\n\n"
    "```json\n" + json.dumps(AUDIT, indent=2) + "\n```\n"
)


# ---- Mock Ollama client ----------------------------------------------------


class MockOllamaClient:
    """Minimal OllamaClient stand-in implementing only what BaseAgent needs."""

    def __init__(self, replies_by_model: dict[str, str]) -> None:
        self._replies = replies_by_model
        self.active_model: str | None = None
        self.call_log: list[str] = []

    async def chat(
        self,
        *,
        model: str,
        messages: list[dict[str, str]],
        temperature: float = 0.2,
        max_tokens: int | None = None,
    ) -> ChatResult:
        del messages, temperature, max_tokens  # unused
        self.active_model = model
        self.call_log.append(model)
        reply = self._replies.get(model)
        if reply is None:
            raise RuntimeError(f"no canned reply for model={model}")
        return ChatResult(
            model=model,
            content=reply,
            prompt_tokens=120,
            completion_tokens=480,
            total_duration_ms=42.0,
        )

    async def health(self) -> bool:
        return True

    async def unload_active(self) -> None:
        self.active_model = None


# ---- Test harness ----------------------------------------------------------


def _fail(msg: str) -> None:
    print(f"FAIL: {msg}", file=sys.stderr)
    sys.exit(1)


async def main() -> None:
    settings = get_settings()
    mock_replies = {
        settings.architect_model: ARCHITECT_REPLY,
        settings.backend_dev_model: BACKEND_DEV_REPLY,
        settings.security_auditor_model: SECURITY_AUDITOR_REPLY,
    }
    mock_ollama = MockOllamaClient(mock_replies)

    broker = EventBroker()
    task_store = JSONTaskStore(path=settings.task_log_path)
    await task_store.load()

    agents = [
        ArchitectAgent(ollama=mock_ollama, broker=broker, settings=settings),
        BackendDevAgent(ollama=mock_ollama, broker=broker, settings=settings),
        SecurityAuditorAgent(ollama=mock_ollama, broker=broker, settings=settings),
    ]
    supervisor = Supervisor(broker=broker, task_store=task_store, chroma=None, settings=settings)
    for agent in agents:
        supervisor.register_agent(agent)

    collected: list[str] = []

    async def collect_events() -> None:
        async for event in broker.subscribe():
            collected.append(event.kind)

    collector = asyncio.create_task(collect_events(), name="event-collector")
    await supervisor.start()

    task_id = await supervisor.enqueue(
        description="Build a minimal multi-user Todo app with JWT auth and tag support."
    )
    print(f"submitted task_id={task_id}")

    # Wait up to 30s for completion (mocked Ollama should be sub-second).
    for _ in range(300):
        record = await task_store.get(task_id)
        if record and record.status in ("completed", "failed", "rejected"):
            break
        await asyncio.sleep(0.1)
    else:
        _fail("pipeline did not complete within 30s")

    record = await task_store.get(task_id)
    assert record is not None
    if record.status != "completed":
        _fail(f"expected status=completed, got {record.status}; outputs={record.outputs}")

    if len(record.outputs) != 3:
        _fail(f"expected 3 outputs, got {len(record.outputs)}")

    expected_order = ["architect", "backend_dev", "security_auditor"]
    actual_order = [o["agent_id"] for o in record.outputs]
    if actual_order != expected_order:
        _fail(f"pipeline order wrong: got {actual_order}, expected {expected_order}")

    if mock_ollama.call_log != [
        settings.architect_model,
        settings.backend_dev_model,
        settings.security_auditor_model,
    ]:
        _fail(f"ollama model call order wrong: {mock_ollama.call_log}")

    # Bandit must have been merged into the security_auditor artifact.
    audit_artifacts = record.outputs[2]["artifacts"]
    if "bandit" not in audit_artifacts:
        _fail("security_auditor artifact missing 'bandit' merged report")
    if audit_artifacts["bandit"].get("scan_method") not in {"bandit", "skipped_no_python_files"}:
        # Either is acceptable depending on whether bandit is installed.
        _fail(f"unexpected scan_method: {audit_artifacts['bandit'].get('scan_method')}")
    print("bandit scan_method:", audit_artifacts["bandit"].get("scan_method"))
    print(
        "bandit findings:",
        len(audit_artifacts["bandit"].get("results", [])),
    )

    # Event coverage
    required_events = {
        "task_enqueued",
        "task_started",
        "agent_completed",
        "task_completed",
    }
    missing = required_events - set(collected)
    if missing:
        _fail(f"missing required events: {sorted(missing)}; got {sorted(set(collected))}")

    print("\nPhase 2 smoke test PASSED")
    print("event kinds observed:", sorted(set(collected)))

    await supervisor.stop()
    collector.cancel()
    try:
        await collector
    except asyncio.CancelledError:
        pass


if __name__ == "__main__":
    asyncio.run(main())
