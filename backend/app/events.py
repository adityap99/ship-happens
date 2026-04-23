"""
events.py — In-process broadcast bus for SSE pipeline updates.

When the supervisor transitions between stages (queued → reproducing → diagnosing
→ repairing → resolved) it calls broadcast().  Every connected SSE client has an
asyncio.Queue subscribed to the bus and receives the event immediately — no polling.
"""
from __future__ import annotations
import asyncio
import json
import logging
from typing import Any

logger = logging.getLogger(__name__)

# Set of all currently-connected subscriber queues.
_subscribers: set[asyncio.Queue] = set()


def subscribe() -> asyncio.Queue:
    """Register a new SSE subscriber. Returns a queue to read events from."""
    q: asyncio.Queue = asyncio.Queue(maxsize=64)
    _subscribers.add(q)
    logger.debug("SSE subscriber added (%d total)", len(_subscribers))
    return q


def unsubscribe(q: asyncio.Queue) -> None:
    """Remove a subscriber when the client disconnects."""
    _subscribers.discard(q)
    logger.debug("SSE subscriber removed (%d total)", len(_subscribers))


def broadcast(data: dict[str, Any]) -> None:
    """
    Push an event to all connected subscribers.
    Non-blocking: uses put_nowait and silently drops if a queue is full.
    """
    payload = json.dumps(data)
    dead: list[asyncio.Queue] = []
    for q in _subscribers:
        try:
            q.put_nowait(payload)
        except asyncio.QueueFull:
            dead.append(q)
    for q in dead:
        _subscribers.discard(q)
