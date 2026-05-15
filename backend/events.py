"""In-process event broker.

Decouples emitters (Supervisor, agents, workspace manager) from subscribers
(WebSocket connections, task log writer). A tiny pub/sub built on
asyncio.Queue avoids pulling Redis or anything else into the stack and is
plenty for the single-process backend.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field

EventKind = Literal[
    "task_enqueued",
    "task_started",
    "agent_reasoning_chunk",
    "agent_attempt_failed",
    "agent_retry",
    "agent_completed",
    "task_completed",
    "task_failed",
    "task_needs_approval",
    "task_approved",
    "task_rejected",
    "task_cancelled",
    "workspace_change",
    "workspace_tree",
    "metrics_tick",
    "system",
]


class AgentEvent(BaseModel):
    """Single event broadcast to dashboard subscribers."""

    event_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    kind: EventKind
    timestamp: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    task_id: str | None = None
    agent_id: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class EventBroker:
    """Fan-out broker. Each subscriber gets its own bounded queue.

    Bounded because a slow dashboard client must not back-pressure the
    Supervisor or eat all memory. On overflow we drop the oldest message
    for that subscriber and log a warning.
    """

    def __init__(self, queue_size: int = 1024) -> None:
        self._queue_size = queue_size
        self._subscribers: set[asyncio.Queue[AgentEvent]] = set()
        self._lock = asyncio.Lock()
        self._history: list[AgentEvent] = []
        self._history_cap = 512

    async def publish(self, event: AgentEvent) -> None:
        """Fan out an event to every subscriber and append to history."""

        async with self._lock:
            self._history.append(event)
            if len(self._history) > self._history_cap:
                self._history = self._history[-self._history_cap :]
            subscribers = list(self._subscribers)

        for q in subscribers:
            if q.full():
                try:
                    _ = q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            await q.put(event)

    async def subscribe(self) -> AsyncIterator[AgentEvent]:
        """Subscribe and yield events forever. Replays recent history first."""

        queue: asyncio.Queue[AgentEvent] = asyncio.Queue(maxsize=self._queue_size)
        async with self._lock:
            for event in self._history:
                if not queue.full():
                    queue.put_nowait(event)
            self._subscribers.add(queue)
        try:
            while True:
                event = await queue.get()
                yield event
        finally:
            async with self._lock:
                self._subscribers.discard(queue)

    def subscriber_count(self) -> int:
        return len(self._subscribers)


_broker_singleton: EventBroker | None = None


def get_event_broker() -> EventBroker:
    global _broker_singleton
    if _broker_singleton is None:
        _broker_singleton = EventBroker()
    return _broker_singleton
