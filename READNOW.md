READ claude.md FIRST. Project is on Windows, venv at .venv already created.

RESUME from Phase 3. Phases 1 and 2 are COMPLETE and verified.

DONE: backend/main.py, supervisor.py, agents/(base_agent, architect, backend_dev, security_auditor, registry), memory/(chroma_store, json_store), utils/(ollama_client, metrics, logging_config), config.py, events.py

MISSING — build in order:

PHASE 3: backend/utils/workspace_manager.py
- sandbox writes to ./workspace/project/ only
- ast.parse before writing .py files
- json.loads before writing .json files
- emit workspace_change WS event on every write
- maintain serializable file tree dict

PHASE 4: full frontend/ React dashboard
- React 18 + Vite + Tailwind + Zustand
- ops-focus layout: metrics rail left, activity feed center dominant
- 5 panels: Activity Feed (auto-scroll), Task Queue, Workspace Tree, System Metrics (VRAM warn >80%), Approval Panel (click=safe, typed yes=destructive)
- JetBrains Mono font, #0A0A0F bg, #F59E0B amber accent
- native WebSocket, no socket.io

PHASE 5: docker-compose.yml
- backend port 8000, frontend port 5173
- localhost only (no 0.0.0.0)
- shared ./workspace volume
- .env inject

After each phase: confirm files created, run syntax check, then continue.
Start with Phase 3 now.