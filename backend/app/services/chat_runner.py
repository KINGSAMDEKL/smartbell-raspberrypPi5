"""Background chat-run manager.

Decouples agent execution from the WebSocket connection so that:

  * a response keeps generating — and is persisted — even if the client
    refreshes, navigates away, or the socket drops mid-stream, and
  * an in-flight run can be cancelled on demand ("stop generating").

The agent run lives in a module-level :class:`_Run` keyed by ``conversation_id``
and executes as an independent ``asyncio.Task``. WebSocket connections are mere
*subscribers*: they register a queue, receive the live event stream (plus a
catch-up ``resume`` of the text generated so far), and can disconnect/reconnect
freely without affecting the run. The run persists the assistant message itself
(final on completion, partial on stop/error) using its OWN database session, so
persistence never depends on a live socket.
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections import defaultdict
from datetime import datetime

from sqlalchemy import select

from app.db.session import session_scope
from app.models.db_models import Conversation, Message, User
from app.services.agent import run_agent

log = logging.getLogger("smartbell.chat_runner")

# Persistent per-conversation subscriber queues (survive run start/stop so a
# socket that connects before a run starts still receives its events).
_subscribers: dict[str, list[asyncio.Queue]] = defaultdict(list)


class _Run:
    """State for one in-flight agent run."""

    __slots__ = ("conversation_id", "task", "buffer", "tool_calls", "status", "user_text")

    def __init__(self, conversation_id: str, user_text: str):
        self.conversation_id = conversation_id
        self.user_text = user_text
        self.task: asyncio.Task | None = None
        self.buffer: str = ""              # assistant text generated so far
        self.tool_calls: list[dict] = []
        self.status: str = "running"       # running | done | error | cancelled


_runs: dict[str, _Run] = {}


# ── Subscriber registry ─────────────────────────────────────────
def add_subscriber(conversation_id: str) -> asyncio.Queue:
    """Register a subscriber queue for a conversation and return it."""
    q: asyncio.Queue = asyncio.Queue()
    _subscribers[conversation_id].append(q)
    return q


def remove_subscriber(conversation_id: str, q: asyncio.Queue) -> None:
    lst = _subscribers.get(conversation_id)
    if lst and q in lst:
        lst.remove(q)
    if lst == []:
        _subscribers.pop(conversation_id, None)


async def _broadcast(conversation_id: str, event: dict) -> None:
    for q in list(_subscribers.get(conversation_id, [])):
        try:
            q.put_nowait(event)
        except Exception:  # pragma: no cover - queue should be unbounded
            pass


# ── Run lifecycle ───────────────────────────────────────────────
def is_running(conversation_id: str) -> bool:
    r = _runs.get(conversation_id)
    return bool(r and r.status == "running")


def get_buffer(conversation_id: str) -> str:
    r = _runs.get(conversation_id)
    return r.buffer if r else ""


def cancel_run(conversation_id: str) -> bool:
    """Request cancellation of an active run. Returns True if one was running."""
    r = _runs.get(conversation_id)
    if r and r.task and r.status == "running":
        r.status = "cancelled"
        r.task.cancel()
        return True
    return False


def start_run(user_id: int, conversation_id: str, user_text: str) -> _Run:
    """Start a background agent run (or return the existing active one)."""
    existing = _runs.get(conversation_id)
    if existing and existing.status == "running":
        return existing
    run = _Run(conversation_id, user_text)
    _runs[conversation_id] = run
    run.task = asyncio.create_task(_execute(run, user_id, conversation_id, user_text))
    return run


async def _execute(run: _Run, user_id: int, conversation_id: str, user_text: str) -> None:
    db = session_scope()
    full_response = ""
    try:
        user = db.get(User, user_id)
        conv = db.get(Conversation, conversation_id)
        if not user or not conv:
            run.status = "error"
            await _broadcast(conversation_id, {"type": "error", "content": "Conversation not found"})
            return

        # History excludes the just-saved user message (saved by the socket layer).
        history_msgs = db.scalars(
            select(Message)
            .where(Message.conversation_id == conversation_id)
            .order_by(Message.created_at)
        ).all()
        history = [{"role": m.role, "content": m.content} for m in history_msgs[:-1]]

        await _broadcast(conversation_id, {"type": "thinking", "content": "Processing your request..."})

        async for event in run_agent(db, user, user_text, history, conversation_id=conversation_id):
            if event.type == "thinking":
                await _broadcast(conversation_id, {"type": "thinking", "content": event.content})
            elif event.type == "tool_call":
                run.tool_calls.append({"name": event.tool_name, "args": event.tool_args})
                await _broadcast(conversation_id, {"type": "tool_call", "tool": event.tool_name, "args": event.tool_args})
            elif event.type == "tool_result":
                await _broadcast(conversation_id, {"type": "tool_result", "tool": event.tool_name, "result": event.tool_result})
            elif event.type == "token":
                full_response += event.content
                run.buffer = full_response
                await _broadcast(conversation_id, {"type": "token", "content": event.content})
            elif event.type == "error":
                full_response = f"[Error: {event.content}]"
                run.buffer = full_response
                run.status = "error"
                await _broadcast(conversation_id, {"type": "error", "content": event.content})
            elif event.type == "done":
                await _broadcast(conversation_id, {"type": "done", "full_response": full_response})

        if run.status == "running":
            run.status = "done"

    except asyncio.CancelledError:
        run.status = "cancelled"
        if full_response.strip():
            full_response = full_response.rstrip() + " _(stopped)_"
        await _broadcast(conversation_id, {"type": "stopped", "full_response": full_response})
        # Cancellation handled; do not re-raise so cleanup below runs.
    except Exception as e:  # pragma: no cover - defensive
        run.status = "error"
        log.exception("chat run failed for conversation %s", conversation_id)
        await _broadcast(conversation_id, {"type": "error", "content": str(e)})
        full_response = full_response or f"[Error: {e}]"
    finally:
        # Persist the assistant message (final, partial, or error) on the run's
        # own session so it survives a disconnected client.
        try:
            if full_response.strip():
                conv = db.get(Conversation, conversation_id)
                if conv:
                    db.add(Message(
                        conversation_id=conversation_id,
                        role="assistant",
                        content=full_response.strip(),
                        tool_calls=json.dumps(run.tool_calls) if run.tool_calls else None,
                    ))
                    conv.updated_at = datetime.utcnow()
                    if conv.title == "New chat":
                        conv.title = user_text[:80]
                    db.commit()
        except Exception:  # pragma: no cover - defensive
            log.exception("failed to persist assistant message for %s", conversation_id)
        finally:
            db.close()
        _runs.pop(conversation_id, None)
