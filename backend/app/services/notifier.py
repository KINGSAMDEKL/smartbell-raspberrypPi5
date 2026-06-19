"""
Notifier — the single source of truth for real-time WebSocket push.

This is a *leaf* module: it owns the connection registries, the async senders
(prune-and-continue), the captured event loop, and the synchronous ``push_*``
wrappers that bridge synchronous writes (and the APScheduler worker thread) onto
the main asyncio event loop without blocking the caller or losing events.

It must NOT import ``agent.py`` / ``timetable_ops`` / ``display.py`` so the import
cycle that exists today is broken (Decision D5). Producers
(``timetable_ops``/``bell_scheduler``) and the WebSocket endpoints
(``api/display.py``) import *this* module, never the other way around.

Design references: Thrust 2.A/2.B, Decisions D5/D6, Requirements 14.1–14.6, 20.2.
"""
from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from typing import TYPE_CHECKING, Awaitable, Callable

if TYPE_CHECKING:  # import-light: avoid pulling FastAPI/starlette at runtime
    from fastapi import WebSocket

log = logging.getLogger(__name__)


# ═══════════════════════════════════════════════════════════════
#  REGISTRIES — single source of truth (moved here from display.py)
# ═══════════════════════════════════════════════════════════════

# Active display WebSocket connections, keyed by class name.
display_connections: dict[str, list["WebSocket"]] = defaultdict(list)
# Bell monitor WebSocket connections.
bell_monitor_connections: list["WebSocket"] = []


# ═══════════════════════════════════════════════════════════════
#  REGISTRATION HELPERS
# ═══════════════════════════════════════════════════════════════

def register_display(class_name: str, ws: "WebSocket") -> None:
    """Register a class-display connection."""
    display_connections[class_name].append(ws)


def unregister_display(class_name: str, ws: "WebSocket") -> None:
    """Remove a class-display connection. Safe if the ws is not present."""
    connections = display_connections.get(class_name)
    if connections and ws in connections:
        connections.remove(ws)


def register_bell_monitor(ws: "WebSocket") -> None:
    """Register a bell-monitor connection."""
    bell_monitor_connections.append(ws)


def unregister_bell_monitor(ws: "WebSocket") -> None:
    """Remove a bell-monitor connection. Safe if the ws is not present."""
    if ws in bell_monitor_connections:
        bell_monitor_connections.remove(ws)


# ═══════════════════════════════════════════════════════════════
#  ASYNC SENDERS — prune-and-continue, never raise (R14.5, R14.6)
# ═══════════════════════════════════════════════════════════════

async def notify_class_display(
    class_name: str, *, message: str | None = None, emergency: bool = False
) -> None:
    """Push an update/notification to all displays showing ``class_name``.

    Iterates a COPY of the connection list so pruning is safe, delivers to every
    live connection, collects connections that raise into a ``dead`` list, then
    removes and logs them after the loop. An empty connection list returns
    cleanly (R14.6).
    """
    if message is None:
        payload: dict = {"type": "update"}
    else:
        payload = {"type": "notification", "message": message, "emergency": emergency}

    connections = display_connections.get(class_name, [])
    dead: list["WebSocket"] = []
    for ws in list(connections):
        try:
            await ws.send_json(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        if ws in connections:
            connections.remove(ws)
    if dead:
        log.warning(
            "notify_class_display: pruned %d dead connection(s) for class %r",
            len(dead),
            class_name,
        )


async def notify_all_displays(*, message: str | None = None, emergency: bool = False) -> None:
    """Push to ALL connected class displays (school-wide event)."""
    for class_name in list(display_connections.keys()):
        await notify_class_display(class_name, message=message, emergency=emergency)


async def notify_bell_monitors(event: dict) -> None:
    """Push a bell event to all bell-monitor pages (for software-bell audio).

    Same prune-and-continue contract as the display senders.
    """
    dead: list["WebSocket"] = []
    for ws in list(bell_monitor_connections):
        try:
            await ws.send_json(event)
        except Exception:
            dead.append(ws)
    for ws in dead:
        if ws in bell_monitor_connections:
            bell_monitor_connections.remove(ws)
    if dead:
        log.warning("notify_bell_monitors: pruned %d dead connection(s)", len(dead))


# ═══════════════════════════════════════════════════════════════
#  EVENT-LOOP CAPTURE + SYNC→ASYNC BRIDGE (Thrust 2, Decision D6)
# ═══════════════════════════════════════════════════════════════

# The main asyncio event loop, captured once at startup via bind_event_loop.
_loop: asyncio.AbstractEventLoop | None = None


def bind_event_loop(loop: asyncio.AbstractEventLoop) -> None:
    """Capture the main asyncio event loop. Called once at startup, before the
    scheduler starts, so the first bell ring can be delivered."""
    global _loop
    _loop = loop


def _schedule(coro_factory: Callable[[], Awaitable[None]]) -> bool:
    """Schedule a push coroutine onto the bound event loop, fire-and-forget.

    Returns ``True`` if the push was scheduled, ``False`` otherwise. NEVER
    raises (R14.3): if the loop is not bound or is closed/closing the caller's
    write is unaffected.

    ``coro_factory`` is a zero-arg callable so the coroutine is created *on the
    loop thread*, avoiding "coroutine was never awaited" warnings when
    scheduling fails.
    """
    loop = _loop
    if loop is None:  # not yet bound (e.g. unit test without a running server)
        return False
    try:
        loop.call_soon_threadsafe(lambda: asyncio.ensure_future(coro_factory()))
        return True
    except RuntimeError:  # loop closed/closing — never break the caller (R14.3)
        log.warning("push dropped: event loop unavailable")
        return False


# ── Sync wrappers — callable from any thread, return promptly, never raise ──
# Names must match tests/conftest.py::_PUSH_FUNCTIONS.

def push_class_update(class_name: str) -> bool:
    """Schedule an "update" push to one class's displays."""
    return _schedule(lambda: notify_class_display(class_name))


def push_class_notification(class_name: str, message: str, emergency: bool = False) -> bool:
    """Schedule a "notification" push to one class's displays."""
    return _schedule(
        lambda: notify_class_display(class_name, message=message, emergency=emergency)
    )


def push_all_update() -> bool:
    """Schedule an "update" push to ALL class displays."""
    return _schedule(lambda: notify_all_displays())


def push_all_notification(message: str, emergency: bool = False) -> bool:
    """Schedule a "notification" push to ALL class displays."""
    return _schedule(lambda: notify_all_displays(message=message, emergency=emergency))


def push_bell_ring(pattern: str) -> bool:
    """Schedule a bell "ring" event to all bell-monitor pages."""
    return _schedule(lambda: notify_bell_monitors({"type": "ring", "pattern": pattern}))


def push_bell_stop() -> bool:
    """Schedule a bell "stop" event to all bell-monitor pages (silences the
    software bell immediately; mirrors the hardware stop)."""
    return _schedule(lambda: notify_bell_monitors({"type": "stop"}))


def push_bell_update() -> bool:
    """Schedule a bell-queue "update" to all bell-monitor pages.

    Fires after a school-wide bell change (modify_bell / cancel_assembly / late
    start) so each bell-monitor page re-fetches the recalculated queue and
    re-arms its client-side auto-ring scheduler immediately (work items C + D).
    """
    return _schedule(lambda: notify_bell_monitors({"type": "update"}))
