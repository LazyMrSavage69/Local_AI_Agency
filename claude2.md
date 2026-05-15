AgentForge: Autonomous Multi-Agent Software Engineering Platform

## Project Identity

AgentForge is an autonomous multi-agent software engineering platform that generates
production-ready web applications through collaborative AI agents. It functions as an
AI-powered engineering organization where specialized agents cooperate inside a shared
workspace to design, develop, review, secure, test, and deploy full-stack applications.

## Hardware Constraints (CRITICAL — Always Respect)

- GPU: NVIDIA RTX 2050 (4GB VRAM)
- RAM: 16GB DDR5
- CPU: Intel Core i5-12th Gen (mobile)
- LLM Runtime: Ollama (local inference only)
- Target Models: Qwen2.5-Coder:7B, DeepSeek-Coder-V2:8B (quantized GGUF q4_K_M)
- Max concurrent model instances: 1 (sequential agent calls, no parallel LLM loading)
- Disk: Assume SSD, optimize for I/O-light operations

## Agent Roster

| Agent ID         | Role                          | Model                   |
|------------------|-------------------------------|-------------------------|
| supervisor       | Orchestration & validation    | qwen2.5-coder:7b        |
| product_manager  | Requirements & user stories   | qwen2.5-coder:7b        |
| architect        | System design & ADRs          | deepseek-coder-v2:8b    |
| frontend_dev     | React/Vite UI generation      | qwen2.5-coder:7b        |
| backend_dev      | FastAPI/Node service code     | deepseek-coder-v2:8b    |
| db_designer      | Schema & migrations           | qwen2.5-coder:7b        |
| security_auditor | SAST & dependency checks      | qwen2.5-coder:7b        |
| qa_engineer      | Test generation & validation  | qwen2.5-coder:7b        |
| devops           | Dockerfile, CI/CD, env config | qwen2.5-coder:7b        |

## Architecture Overview

agentforge/
├── backend/
│   ├── main.py              # FastAPI app entry point
│   ├── supervisor.py        # Supervisor Agent logic
│   ├── agents/
│   │   ├── base_agent.py    # Abstract Agent class
│   │   ├── architect.py
│   │   ├── backend_dev.py
│   │   ├── security_auditor.py
│   │   └── ...
│   ├── memory/
│   │   ├── chroma_store.py
│   │   └── json_store.py
│   ├── workspace/           # Generated project files (gitignored)
│   └── utils/
│       ├── ollama_client.py
│       ├── workspace_manager.py
│       └── security.py
├── frontend/
│   ├── src/
│   │   ├── components/
│   │   │   ├── AgentCard.jsx
│   │   │   ├── TaskLog.jsx
│   │   │   ├── MetricsBar.jsx
│   │   │   └── WorkspaceTree.jsx
│   │   ├── store/
│   │   ├── hooks/
│   │   └── App.jsx
│   └── vite.config.js
├── docker-compose.yml
├── CLAUDE.md
└── .env.example

## Tech Stack

- Backend: Python 3.11+, FastAPI, asyncio.Queue, ollama SDK, ChromaDB, structlog, pydantic, psutil, pynvml, bandit, pip-audit
- Frontend: React 18, Vite, Tailwind CSS v3, Zustand, Recharts, Lucide React, native WebSocket
- DevOps: Docker, docker-compose, Caddy

## Agent I/O Contract (Pydantic — mandatory on all agents)

class AgentTask(BaseModel):
    task_id: str
    agent_id: str
    instruction: str
    context: dict
    previous_outputs: list[dict]

class AgentOutput(BaseModel):
    task_id: str
    agent_id: str
    status: Literal["success", "failure", "needs_approval"]
    artifacts: dict
    reasoning: str
    next_suggested_agent: str | None

## Coding Standards (Non-Negotiable)

- Type hints everywhere in Python
- Async by default — all agent calls are async def, never blocking
- One LLM call at a time — Supervisor must await each agent sequentially
- No secrets in code — all config via os.getenv() with .env loading at startup
- Validate before writing — generated code must pass syntax check before writing to workspace/
- Structured logging via structlog (JSON format), never print()
- Human approval gates — destructive operations require POST /api/approve/{task_id}
- No subprocess with shell=True
- No path traversal — all writes go through workspace_manager.py
- No outbound HTTP except localhost:11434 (Ollama)
- Dependencies pinned in requirements.txt and audited by pip-audit on startup
- Use httpx.AsyncClient, never requests in async paths

## REST + WebSocket API

- POST   /api/task               → enqueue a new task
- GET    /api/tasks              → list all tasks and statuses
- POST   /api/approve/{task_id}  → approve a task pending human gate
- GET    /api/metrics            → CPU, RAM, GPU VRAM, queue depth
- WS     /ws                     → real-time agent event stream

## Metrics Endpoint Response Shape

{
  "cpu_percent": 34.2,
  "ram_used_gb": 9.1,
  "ram_total_gb": 16.0,
  "gpu_vram_used_mb": 2048,
  "gpu_vram_total_mb": 4096,
  "active_agent": "architect",
  "queue_depth": 3
}

Use psutil for CPU/RAM. Use pynvml for GPU VRAM — return nulls gracefully if drivers absent.

## Dashboard Design Language

- Dark terminal / cyberpunk-industrial aesthetic
- Font: JetBrains Mono (Google Fonts) for logs and code
- Primary accent: amber #F59E0B on near-black background #0A0A0F
- Dense, information-rich layout — power-user ops center, not a consumer app
- No decorative shadows or excessive rounding