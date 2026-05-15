"""Agent registry.

Single bottleneck for wiring concrete agents into the Supervisor. We
register all four roles -- architect, backend_dev, frontend_dev,
security_auditor -- and let the Supervisor decide which dev agents to
run based on the Architect's chosen ``targets`` array.
"""

from __future__ import annotations

from backend.agents.architect import ArchitectAgent
from backend.agents.backend_dev import BackendDevAgent
from backend.agents.base_agent import BaseAgent
from backend.agents.frontend_dev import FrontendDevAgent
from backend.agents.security_auditor import SecurityAuditorAgent
from backend.supervisor import Supervisor
from backend.utils.logging_config import get_logger

log = get_logger(__name__)


def build_agents() -> list[BaseAgent]:
    """Instantiate every agent the Supervisor should know about."""

    return [
        ArchitectAgent(),
        BackendDevAgent(),
        FrontendDevAgent(),
        SecurityAuditorAgent(),
    ]


def register_all(supervisor: Supervisor) -> list[str]:
    """Build agents and register them on the supervisor. Returns agent_ids."""

    agents = build_agents()
    for agent in agents:
        supervisor.register_agent(agent)
    ids = [a.agent_id for a in agents]
    log.info("agents_registered", agent_ids=ids, count=len(ids))
    return ids
