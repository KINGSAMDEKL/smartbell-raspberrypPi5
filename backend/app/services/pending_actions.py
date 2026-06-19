"""Cross-turn pending-action store for the two-phase preview/confirm mechanism.

This module backs the architectural confirm-before-action enforcement described in the
design's *Thrust 1.B.2 — Two-phase preview/confirm*. Live probing proved the Qwen 2.5 3B
model cannot be trusted to ask "Proceed?" before invoking a write tool (0/12), so every
Write_Action first produces a validated-but-uncommitted preview that is stored here as a
``PendingAction``. The real database write only happens later, when the originating
conversation explicitly confirms the stored action via ``confirm_action`` (Phase 2).

Design properties this module guarantees:
- **In-memory, conversation-keyed.** Records are stored in a module-level dict keyed by
  ``conversation_id`` → ``{pending_id -> PendingAction}``. This scopes confirmation to the
  chat that created the preview (a ``pending_id`` from one conversation cannot be confirmed
  from another).
- **One-shot, TTL-checked ``consume``.** ``consume`` atomically returns a still-valid record
  and flips its status to ``"applied"``. A second ``consume`` of the same id — or a consume
  of an expired / unknown id — returns ``None``. This is what makes the Phase-2 commit
  idempotent and safe (R6.11).
- **Model-free and deterministic-testable (R20.1).** No imports of ``agent`` / ``timetable_ops``
  (avoids cycles); it only manages pending-action records. Every operation accepts an optional
  injectable ``now`` clock so expiry/idempotency behaviour can be tested without sleeping and
  without a model or DB.

Clock-injection approach
------------------------
Each operation takes an optional ``now: datetime | None`` parameter, defaulting to
``datetime.now()`` (naive, matching the rest of the codebase). This mirrors the existing
``services/context.build_system_prompt(..., *, now=None)`` convention. Tests pass an explicit
``now`` (e.g. a far-future timestamp) to deterministically drive expiry and one-shot behaviour
without monkeypatching or real time passing.

Thread-safety
-------------
The store may be touched from the request thread and (rarely) elsewhere, so all mutations are
guarded by a module-level ``threading.Lock``.
"""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Optional

# Default validity window for a pending action. Confirming after this commits nothing (R6.13).
DEFAULT_TTL_SECONDS: int = 300  # 5 minutes

# Lifecycle states for a pending action. ``consume`` flips "pending" -> "applied" (one-shot).
STATUS_PENDING: str = "pending"
STATUS_APPLIED: str = "applied"


@dataclass
class PendingAction:
    """A validated, uncommitted Write_Action awaiting explicit confirmation.

    Fields mirror the design's ``PendingAction`` shape (Thrust 1.B.2 / Data Models):

    - ``pending_id``: opaque token (uuid4 hex) surfaced to the user/agent in the preview.
    - ``conversation_id``: scopes confirmation to the originating chat.
    - ``tool_name``: which write tool to commit in Phase 2.
    - ``args``: validated args ready to commit.
    - ``summary``: human-readable "what WOULD change".
    - ``created_at`` / ``expires_at``: TTL window; confirming after ``expires_at`` commits nothing.
    - ``status``: ``"pending"`` -> ``"applied"`` (one-shot, flipped by ``consume``).
    """

    pending_id: str
    conversation_id: str
    tool_name: str
    args: dict[str, Any]
    summary: str
    created_at: datetime
    expires_at: datetime
    status: str = STATUS_PENDING

    def is_expired(self, now: datetime) -> bool:
        """True if this action's TTL window has elapsed at ``now``."""
        return now >= self.expires_at

    def is_consumable(self, now: datetime) -> bool:
        """True only if the action is still pending and not past its TTL."""
        return self.status == STATUS_PENDING and not self.is_expired(now)


# Module-level store: conversation_id -> {pending_id -> PendingAction}.
_store: dict[str, dict[str, PendingAction]] = {}
_lock = threading.Lock()


def _resolve_now(now: Optional[datetime]) -> datetime:
    """Return the injected clock value, or the current naive time by default."""
    return now if now is not None else datetime.now()


def create(
    conversation_id: str,
    tool_name: str,
    args: dict[str, Any],
    summary: str,
    *,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    now: Optional[datetime] = None,
) -> str:
    """Store a new pending action and return its opaque ``pending_id``.

    The record is created with ``status="pending"``, ``created_at=now`` and
    ``expires_at=now + ttl_seconds``. ``pending_id`` is a fresh uuid4 hex token.
    """
    current = _resolve_now(now)
    pending_id = uuid.uuid4().hex
    action = PendingAction(
        pending_id=pending_id,
        conversation_id=conversation_id,
        tool_name=tool_name,
        args=args,
        summary=summary,
        created_at=current,
        expires_at=current + timedelta(seconds=ttl_seconds),
        status=STATUS_PENDING,
    )
    with _lock:
        _store.setdefault(conversation_id, {})[pending_id] = action
    return pending_id


def get(
    conversation_id: str,
    pending_id: str,
    *,
    now: Optional[datetime] = None,
) -> Optional[PendingAction]:
    """Return the record only if it is valid; otherwise ``None``.

    Valid means: it exists, belongs to ``conversation_id``, is still ``"pending"``, and is
    not past its TTL. Does not mutate state (use ``consume`` for the one-shot commit path).
    """
    current = _resolve_now(now)
    with _lock:
        action = _store.get(conversation_id, {}).get(pending_id)
        if action is None or not action.is_consumable(current):
            return None
        return action


def latest(
    conversation_id: str,
    *,
    now: Optional[datetime] = None,
) -> Optional[PendingAction]:
    """Return the most-recently created still-valid pending action, or ``None``.

    This backs the deterministic-confirm path (work item C): a small model cannot
    reliably echo an opaque ``pending_id`` back when the user simply says "yes",
    so the agent commits the latest preview for the conversation. "Valid" means
    still ``"pending"`` and within its TTL. Does not mutate state.
    """
    current = _resolve_now(now)
    with _lock:
        actions = _store.get(conversation_id, {})
        candidates = [a for a in actions.values() if a.is_consumable(current)]
        if not candidates:
            return None
        return max(candidates, key=lambda a: a.created_at)


def has_pending(conversation_id: str, *, now: Optional[datetime] = None) -> bool:
    """True if the conversation has at least one still-valid pending action."""
    return latest(conversation_id, now=now) is not None


def consume(
    conversation_id: str,
    pending_id: str,
    *,
    now: Optional[datetime] = None,
) -> Optional[PendingAction]:
    """Atomically return a valid record and flip it to ``"applied"`` (one-shot).

    Returns ``None`` for unknown, expired, or already-applied ids. Because the flip happens
    under the lock, a second ``consume`` of the same id returns ``None`` — making the Phase-2
    commit idempotent and safe (R6.11).
    """
    current = _resolve_now(now)
    with _lock:
        action = _store.get(conversation_id, {}).get(pending_id)
        if action is None or not action.is_consumable(current):
            return None
        action.status = STATUS_APPLIED
        return action


def sweep(*, now: Optional[datetime] = None) -> int:
    """Drop expired entries and return the number of records removed."""
    current = _resolve_now(now)
    removed = 0
    with _lock:
        for conversation_id in list(_store.keys()):
            actions = _store[conversation_id]
            for pending_id in list(actions.keys()):
                if actions[pending_id].is_expired(current):
                    del actions[pending_id]
                    removed += 1
            if not actions:
                del _store[conversation_id]
    return removed


def _reset() -> None:
    """Clear the entire store. Intended for test isolation only."""
    with _lock:
        _store.clear()
