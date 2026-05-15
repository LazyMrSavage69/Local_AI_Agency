Read CLAUDE.md at the project root before doing anything. All conventions,
constraints, and stack decisions are defined there — treat it as ground truth.

---

PHASE 0 — Discovery Interview (MANDATORY — do not skip or abbreviate)

Before writing a single line of code, you must interview me as a senior engineer
would before starting a project. Ask me the following questions ONE GROUP AT A TIME.
Wait for my full answer before showing the next group. Do not proceed to Phase 1
until all groups are complete and you have confirmed my answers back to me.

GROUP A — Project Scope
1. What is the first application you want AgentForge to build as its demo target?
   (e.g. a todo app, a SaaS dashboard, an e-commerce backend — this becomes the
   first task fed into the pipeline so the agents have a real goal to work toward)
2. Should the platform support multiple concurrent projects, or one project at a time?
3. Do you want a "dry run" mode where agents reason and plan but do not write files?

GROUP B — Agent Behavior
4. When an agent produces output you dislike, should it automatically retry with
   a revised prompt, or always pause and ask you for guidance first?
5. Should agents explain their reasoning step by step before producing artifacts
   (slower but more transparent), or produce artifacts directly (faster)?
6. Are there any agents from the roster you want to disable or rename for now?

GROUP C — Memory & Persistence
7. Do you want agents to remember decisions across sessions using ChromaDB,
   or start fresh each session (simpler, less disk usage)?
8. Should the Supervisor store a summary of every completed task to a JSON log
   that persists between docker-compose restarts?

GROUP D — Dashboard & UX
9. Do you want the Approval Panel to require a typed confirmation (e.g. "yes")
   or is a single button click enough for approval gates?
10. Should the dashboard auto-scroll the Activity Feed, or let you scroll freely?
11. Any panels you want to hide or reorder by default?

GROUP E — Security & Deployment
12. Will this run on localhost only, or do you need it accessible on your LAN
    (e.g. from another device on the same network)?
13. Should generated code be automatically committed to a local git repo inside
    workspace/, or do you manage version control manually?
14. Any folders, file extensions, or shell commands that should be permanently
    blacklisted from the security layer regardless of agent requests?

---

After I answer all five groups, do the following before touching any code:

- Echo back a structured "Project Configuration Summary" covering every decision
- Flag any answers that conflict with the hardware constraints in CLAUDE.md
  (e.g. if I request parallel agent execution, warn me about the 4GB VRAM limit)
- List any assumptions you are making where I gave no answer
- Ask me one final question: "Are you happy with this configuration, or would you
  like to change anything before I start building?"

Only after I say yes do you proceed to Phase 1.

---

PHASE 1 — Backend Skeleton

Create the FastAPI backend, incorporating all answers from Phase 0:
- main.py with lifespan startup: load .env, init ChromaDB (if enabled), start Supervisor loop
- supervisor.py with asyncio.Queue dispatcher — sequential calls only, one LLM at a time
- agents/base_agent.py abstract class with AgentTask and AgentOutput Pydantic models
- utils/ollama_client.py async wrapper around the Ollama Python SDK
- WebSocket endpoint at /ws streaming agent events to the frontend
- REST endpoints: POST /api/task, GET /api/tasks, POST /api/approve/{task_id}, GET /api/metrics
- Structured JSON logging via structlog throughout
- If dry_run mode was requested: add a DRY_RUN env flag that skips file writes
  and logs "[DRY RUN]" prefixed reasoning traces instead

---

PHASE 2 — Three Core Agents

Implement as concrete subclasses of BaseAgent.
Apply the retry_or_pause behavior chosen in Group B to all three agents.
Apply the step_by_step reasoning preference chosen in Group B to all three agents.

1. agents/architect.py
   - Input: project description string
   - Output: system design ADR as structured JSON artifact
   - Model: deepseek-coder-v2:8b

2. agents/backend_dev.py
   - Input: ADR from architect
   - Output: FastAPI boilerplate code files as artifacts
   - Model: deepseek-coder-v2:8b

3. agents/security_auditor.py
   - Input: generated Python file paths
   - Output: bandit findings as structured JSON artifact
   - Model: qwen2.5-coder:7b

Rules for all agents:
- Use ollama_client.py for all LLM calls, never call Ollama directly
- Return valid AgentOutput in all cases
- If LLM output cannot be parsed: apply the retry/pause strategy from Group B
- Never load two models simultaneously (hardware constraint, non-negotiable)
- If step-by-step reasoning was chosen: the reasoning field in AgentOutput must
  contain numbered thought steps before the conclusion

---

PHASE 3 — Workspace Manager

Create utils/workspace_manager.py:
- Sandbox all file writes strictly inside ./workspace/project/
- Apply the permanent blacklist from Group E (extensions, paths, commands)
- Validate Python syntax with ast.parse before writing any .py file
- Validate JSON with json.loads before writing any .json file
- Emit a workspace_change WebSocket event on every successful file write
- Maintain a serializable file tree dict sent to frontend on connection and on change
- If git_auto_commit was enabled in Group E: run git add + git commit after each
  successful workspace write, with the agent ID and task ID as the commit message

---

PHASE 4 — React Dashboard

Build frontend/src/ with React 18 + Vite + Tailwind + Zustand.

Apply layout preferences from Group D before writing any component.

Five panels required:
1. Agent Activity Feed
   - Live agent reasoning traces streamed via WebSocket
   - Apply auto-scroll preference from Group D
   - Show step-by-step reasoning if that mode was chosen

2. Task Queue
   - Pending / active / completed tasks with color-coded status badges
   - Each task shows which agent is currently handling it

3. Workspace Tree
   - Real-time file explorer updated via workspace_change events
   - Show [DRY RUN] badge on files if dry run mode is active

4. System Metrics
   - CPU%, RAM%, GPU VRAM% polled every 2s from GET /api/metrics
   - Visual warning if GPU VRAM exceeds 80% (3.2GB on RTX 2050)

5. Approval Panel
   - Tasks with status needs_approval listed with full reasoning trace visible
   - Apply confirmation style from Group D (typed "yes" or single click)
   - Rejected tasks return to queue with a rejection_reason field for the agent

Design language from CLAUDE.md: JetBrains Mono, #0A0A0F background,
#F59E0B amber accent, dense terminal aesthetic, no decorative shadows.

---

PHASE 5 — Docker Compose

Write docker-compose.yml:
- backend service: FastAPI on port 8000
- frontend service: Vite dev server on port 5173
- If LAN access was requested in Group E: bind to 0.0.0.0 and add a comment
  warning the user this exposes the approval panel to the local network
- Shared volume mounted at ./workspace
- .env file injected into backend service
- Include .env.example with all required variable names and placeholder values

---

PHASE 6 — Metrics Endpoint

Implement GET /api/metrics returning:
{
  "cpu_percent": float,
  "ram_used_gb": float,
  "ram_total_gb": 16.0,
  "gpu_vram_used_mb": int | null,
  "gpu_vram_total_mb": 4096 | null,
  "active_agent": str | null,
  "queue_depth": int,
  "dry_run": bool
}

Use psutil for CPU and RAM. Use pynvml for GPU VRAM.
If pynvml fails, return null for GPU fields — never crash the endpoint.

---

Definition of Done

[ ] docker-compose up starts both services with no errors
[ ] POST /api/task triggers the full Supervisor → Architect → Backend Dev → Security Auditor pipeline
[ ] Agent reasoning streams live into the Activity Feed
[ ] Generated files appear in Workspace Tree as written (or marked [DRY RUN])
[ ] Metrics refresh every 2 seconds with VRAM warning above 80%
[ ] Approval Panel blocks execution and applies the confirmation style I chose
[ ] All Phase 0 configuration decisions are reflected in the running system

---

Begin with Phase 0, Group A. Ask only Group A now and wait for my answers.