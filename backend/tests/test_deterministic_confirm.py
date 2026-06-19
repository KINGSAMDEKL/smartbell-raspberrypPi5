"""Tests for the deterministic-confirm + live-clock work items (B, C).

These cover the changes that let a small model commit a previewed write when the
user simply says "yes" (work item C) and that expose the latest-pending lookup
used to drive it. They run deterministically and WITHOUT a live model: the
deterministic-confirm path in ``run_agent`` returns before any model call, and
the pending-store helpers are model-free.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import select

from app.models.db_models import ActiveWeekTimetable, SchoolClass, User
from app.models.enums import PeriodStatus
from app.services import agent, pending_actions, timetable_ops, validation_service, week_generator
from app.services.agent import _is_affirmative, execute_tool, run_agent

CONV = "conv-det"


class _FixedToday:
    def __init__(self, d: date) -> None:
        self._d = d

    def today(self) -> date:
        return self._d


@contextmanager
def _simulate_today(d: date):
    targets = (agent, validation_service, timetable_ops)
    originals = [m.date for m in targets]
    fixed = _FixedToday(d)
    for m in targets:
        m.date = fixed
    try:
        yield
    finally:
        for m, orig in zip(targets, originals):
            m.date = orig


def _real_monday() -> date:
    return week_generator.get_week_start()


@pytest.fixture
def active_db(seeded_db):
    week_generator.generate_active_week(seeded_db, force=True)
    week_generator.generate_next_week(seeded_db, force=True)
    pending_actions._reset()
    return seeded_db


def _user(db, username: str) -> User:
    return db.scalar(select(User).where(User.username == username))


# ── _is_affirmative ───────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "msg",
    ["yes", "Yes", "yeah", "YEP", "ok", "okay", "confirm", "proceed",
     "go ahead", "do it", "yes please", "  yes!  ", "ndiyo", "sawa",
     "yeah just do it", "yeah proceed", "ok do it please", "go ahead and do it"],
)
def test_affirmative_matches_clear_confirmations(msg):
    assert _is_affirmative(msg) is True


@pytest.mark.parametrize(
    "msg",
    ["", "no", "not now", "yes but first show me Form 2C", "no not that",
     "cancel period 3", "what is happening now?", "maybe later", "yesterday",
     "show me the timetable", "who teaches maths"],
)
def test_affirmative_rejects_non_confirmations(msg):
    assert _is_affirmative(msg) is False


# ── pending_actions.latest / has_pending ───────────────────────────────────────
def test_latest_returns_most_recent_consumable():
    pending_actions._reset()
    base = datetime(2026, 6, 8, 9, 0, 0)
    first = pending_actions.create(CONV, "modify_period", {"a": 1}, "first", now=base)
    second = pending_actions.create(
        CONV, "modify_period", {"a": 2}, "second", now=base + timedelta(seconds=10)
    )
    assert pending_actions.has_pending(CONV, now=base + timedelta(seconds=20)) is True
    latest = pending_actions.latest(CONV, now=base + timedelta(seconds=20))
    assert latest is not None and latest.pending_id == second
    assert latest.pending_id != first


def test_latest_none_when_empty_or_expired():
    pending_actions._reset()
    base = datetime(2026, 6, 8, 9, 0, 0)
    assert pending_actions.latest("nobody") is None
    assert pending_actions.has_pending("nobody") is False
    pending_actions.create(CONV, "modify_period", {"a": 1}, "s", now=base)
    far = base + timedelta(days=3650)
    assert pending_actions.latest(CONV, now=far) is None
    assert pending_actions.has_pending(CONV, now=far) is False


# ── confirm_action defaults to the latest pending action ────────────────────────
def test_confirm_action_without_pending_id_commits_latest(active_db):
    """A confirm_action with no pending_id commits the most recent preview (R6.8 + C)."""
    pending_actions._reset()
    academic = _user(active_db, "academic")
    with _simulate_today(_real_monday()):
        preview = execute_tool(
            active_db, academic, "modify_period",
            {"action": "cancel", "class_name": "Form 1A", "period": 5, "day": "tue"},
            conversation_id=CONV,
        )
        assert preview.get("status") == "needs_confirmation", preview
        # No pending_id supplied — handler should default to the latest.
        commit = execute_tool(
            active_db, academic, "confirm_action", {}, conversation_id=CONV,
        )
    assert commit.get("success") is True, commit


def test_confirm_action_without_pending_id_and_no_pending_is_safe(active_db):
    pending_actions._reset()
    academic = _user(active_db, "academic")
    result = execute_tool(active_db, academic, "confirm_action", {}, conversation_id=CONV)
    assert result.get("error") == "no_pending_action"


# ── run_agent deterministic confirm path ────────────────────────────────────────
@pytest.mark.asyncio
async def test_run_agent_yes_commits_pending_without_model(active_db, monkeypatch):
    """When a preview is pending and the user says 'yes', run_agent commits it
    directly — without ever calling the model."""
    pending_actions._reset()
    academic = _user(active_db, "academic")

    # Guard: the model must NOT be called on the deterministic-confirm path.
    async def _boom(*a, **k):  # pragma: no cover - should never run
        raise AssertionError("model should not be called on the deterministic confirm path")

    monkeypatch.setattr(agent, "_call_llm", _boom)

    with _simulate_today(_real_monday()):
        preview = execute_tool(
            active_db, academic, "modify_period",
            {"action": "cancel", "class_name": "Form 1A", "period": 6, "day": "tue"},
            conversation_id=CONV,
        )
        assert preview.get("status") == "needs_confirmation", preview

        events = []
        async for ev in run_agent(active_db, academic, "yes", conversation_id=CONV):
            events.append(ev)

    types = [e.type for e in events]
    assert "tool_call" in types
    confirm_calls = [e for e in events if e.type == "tool_call" and e.tool_name == "confirm_action"]
    assert confirm_calls, types
    results = [e.tool_result for e in events if e.type == "tool_result"]
    assert any(r.get("success") is True for r in results), results
    assert types[-1] == "done"
