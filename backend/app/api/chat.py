"""
Chat API — REST endpoints for conversation management + WebSocket for streaming.

REST:
  POST /api/chat/new          → create a new conversation
  GET  /api/chat/history      → list user's conversations
  GET  /api/chat/{id}/messages → get messages for a conversation
  DELETE /api/chat/{id}       → delete a conversation

WebSocket:
  WS /ws/chat/{conversation_id} → streaming agent interaction
"""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.core.config import settings
from app.core.security import decode_access_token
from app.db.session import get_db, session_scope
from app.models.db_models import Conversation, Message, User
from app.services.agent import StreamEvent, run_agent
from app.services import chat_runner

router = APIRouter(prefix="/api/chat", tags=["chat"])


# ── Schemas ─────────────────────────────────────────────────────
class NewChatRequest(BaseModel):
    title: str = "New chat"


class ChatMessageRequest(BaseModel):
    message: str


class ConversationOut(BaseModel):
    id: str
    title: str
    created_at: str
    updated_at: str


class MessageOut(BaseModel):
    id: int
    role: str
    content: str
    tool_calls: str | None = None
    created_at: str


# ── REST Endpoints ──────────────────────────────────────────────
@router.post("/new", response_model=ConversationOut)
def create_conversation(
    body: NewChatRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    conv = Conversation(
        id=str(uuid.uuid4()),
        user_id=user.id,
        title=body.title,
    )
    db.add(conv)
    db.commit()
    db.refresh(conv)
    return ConversationOut(
        id=conv.id,
        title=conv.title,
        created_at=conv.created_at.isoformat(),
        updated_at=conv.updated_at.isoformat(),
    )


@router.get("/history", response_model=list[ConversationOut])
def get_history(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    limit: int = Query(50, le=200),
):
    convos = db.scalars(
        select(Conversation)
        .where(Conversation.user_id == user.id)
        .order_by(Conversation.updated_at.desc())
        .limit(limit)
    ).all()
    return [
        ConversationOut(
            id=c.id,
            title=c.title,
            created_at=c.created_at.isoformat(),
            updated_at=c.updated_at.isoformat(),
        )
        for c in convos
    ]


@router.get("/{conversation_id}/messages", response_model=list[MessageOut])
def get_messages(
    conversation_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    conv = db.get(Conversation, conversation_id)
    if not conv or conv.user_id != user.id:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    msgs = db.scalars(
        select(Message)
        .where(Message.conversation_id == conversation_id)
        .order_by(Message.created_at)
    ).all()
    return [
        MessageOut(
            id=m.id,
            role=m.role,
            content=m.content,
            tool_calls=m.tool_calls,
            created_at=m.created_at.isoformat(),
        )
        for m in msgs
    ]


@router.delete("/{conversation_id}")
def delete_conversation(
    conversation_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    conv = db.get(Conversation, conversation_id)
    if not conv or conv.user_id != user.id:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    db.delete(conv)
    db.commit()
    return {"ok": True}


@router.post("/{conversation_id}/rename")
def rename_conversation(
    conversation_id: str,
    body: NewChatRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    conv = db.get(Conversation, conversation_id)
    if not conv or conv.user_id != user.id:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    conv.title = body.title
    db.commit()
    return {"ok": True}


# ── WebSocket — streaming chat ──────────────────────────────────
async def chat_websocket(websocket: WebSocket, conversation_id: str):
    """
    WebSocket endpoint for real-time streaming chat.

    The agent run is executed in the background by ``services.chat_runner`` and
    is NOT tied to this socket — so a refresh/disconnect keeps the response
    generating and persisting. This socket is a subscriber: it forwards the live
    event stream, sends a ``resume`` catch-up if a run is already in progress,
    and can request cancellation via a ``{"type": "stop"}`` message.

    Protocol:
      Client sends: {"type": "message", "content": "..."}
                    {"type": "stop"}
      Server sends: {"type": "thinking", "content": "..."}
                    {"type": "tool_call", "tool": "...", "args": {...}}
                    {"type": "tool_result", "tool": "...", "result": {...}}
                    {"type": "resume", "content": "<text so far>"}
                    {"type": "token", "content": "..."}
                    {"type": "done", "full_response": "..."}
                    {"type": "stopped", "full_response": "..."}
                    {"type": "error", "content": "..."}
    """
    # Authenticate from cookie or query param
    token = websocket.cookies.get(settings.COOKIE_NAME)
    if not token:
        token = websocket.query_params.get("token")
    if not token:
        await websocket.close(code=4001, reason="Not authenticated")
        return

    payload = decode_access_token(token)
    if not payload:
        await websocket.close(code=4001, reason="Token expired")
        return

    user_id = int(payload.get("sub", 0))

    await websocket.accept()

    db = session_scope()
    queue: "asyncio.Queue | None" = None
    try:
        user = db.get(User, user_id)
        if not user:
            await websocket.send_json({"type": "error", "content": "User not found"})
            await websocket.close()
            return

        # Verify conversation belongs to user
        conv = db.get(Conversation, conversation_id)
        if not conv or conv.user_id != user.id:
            await websocket.send_json({"type": "error", "content": "Conversation not found"})
            await websocket.close()
            return

        # Subscribe to this conversation's live event stream.
        queue = chat_runner.add_subscriber(conversation_id)

        # If a run is already in progress (e.g. the client just refreshed mid
        # response), catch the reconnecting client up with the text so far.
        if chat_runner.is_running(conversation_id):
            await websocket.send_json({"type": "resume", "content": chat_runner.get_buffer(conversation_id)})

        async def _pump() -> None:
            """Forward broadcast events from the run to this socket."""
            while True:
                event = await queue.get()
                await websocket.send_json(event)

        async def _reader() -> None:
            """Handle inbound client messages: new prompts and stop requests."""
            while True:
                data = await websocket.receive_json()
                kind = data.get("type")
                if kind == "stop":
                    chat_runner.cancel_run(conversation_id)
                    continue
                if kind != "message":
                    continue
                user_text = (data.get("content") or "").strip()
                if not user_text:
                    continue
                # Ignore a new prompt while one is still generating.
                if chat_runner.is_running(conversation_id):
                    continue
                # Persist the user message, then launch the background run.
                db.add(Message(conversation_id=conversation_id, role="user", content=user_text))
                db.commit()
                chat_runner.start_run(user_id, conversation_id, user_text)

        pump_task = asyncio.create_task(_pump())
        reader_task = asyncio.create_task(_reader())
        done, pending = await asyncio.wait(
            {pump_task, reader_task}, return_when=asyncio.FIRST_COMPLETED
        )
        for t in pending:
            t.cancel()
        # Surface unexpected errors from whichever task finished first.
        for t in done:
            exc = t.exception()
            if exc and not isinstance(exc, WebSocketDisconnect):
                raise exc

    except WebSocketDisconnect:
        pass
    except Exception as e:
        try:
            await websocket.send_json({"type": "error", "content": str(e)})
        except Exception:
            pass
    finally:
        if queue is not None:
            chat_runner.remove_subscriber(conversation_id, queue)
        db.close()
