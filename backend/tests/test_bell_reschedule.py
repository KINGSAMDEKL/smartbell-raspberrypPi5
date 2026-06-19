"""Tests for mid-day live bell rescheduling (work item F).

A successful bell-affecting school_event for *today* must rebuild the live ring
jobs immediately (instead of waiting for the midnight cron). The scheduler is
not running under tests, so we assert the wiring by spying on
``bell_scheduler.reschedule_today`` and confirm it is a safe no-op when the
scheduler is absent.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date

import pytest
from sqlalchemy import select

from app.models.db_models import User, SchoolClass
from app.services import agent, bell_scheduler, pending_actions, timetable_ops, validation_service, week_generator
from app.services.agent import execute_tool

CONV = "conv-bell"


class _FixedToday:
    """Proxy that fixes ``today()`` but delegates everything else (e.g.
    ``fromisoformat``, ``combine``) to the real ``date`` class."""

    def __init__(self, d: date) -> None:
        self._d = d

    def today(self) -> date:
        return self._d

    def __getattr__(self, name):
        return getattr(date, name)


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


def _preview_then_confirm(db, user, tool, args):
    preview = execute_tool(db, user, tool, dict(args), conversation_id=CONV)
    assert preview.get("status") == "needs_confirmation", preview
    commit = execute_tool(
        db, user, "confirm_action", {"pending_id": preview["pending_id"]}, conversation_id=CONV,
    )
    return preview, commit


def test_reschedule_today_is_safe_noop_without_scheduler(monkeypatch):
    """reschedule_today never raises and returns False when no scheduler runs."""
    monkeypatch.setattr(bell_scheduler, "scheduler", None)
    assert bell_scheduler.reschedule_today() is False


def test_modify_bell_today_triggers_live_reschedule(active_db, notifier_spy, monkeypatch):
    """A successful modify_bell for today reschedules the live rings immediately."""
    pending_actions._reset()
    academic = _user(active_db, "academic")

    calls = {"n": 0}
    monkeypatch.setattr(bell_scheduler, "reschedule_today", lambda: calls.__setitem__("n", calls["n"] + 1) or True)

    with _simulate_today(_real_monday()):
        # No explicit date -> applies to "today" (the simulated Monday).
        _, commit = _preview_then_confirm(
            active_db, academic, "school_event",
            {"event_type": "modify_bell", "class_name": "Short Break", "minutes": 10},
        )
    assert commit.get("success") is True, commit
    assert calls["n"] == 1, "live reschedule must fire once for a same-day bell change"


def test_modify_bell_future_day_does_not_reschedule_today(active_db, notifier_spy, monkeypatch):
    """A bell change dated for another day must NOT touch today's live rings."""
    pending_actions._reset()
    academic = _user(active_db, "academic")

    calls = {"n": 0}
    monkeypatch.setattr(bell_scheduler, "reschedule_today", lambda: calls.__setitem__("n", calls["n"] + 1) or True)

    # Simulate today = Monday but target the bell change at a different weekday.
    with _simulate_today(_real_monday()):
        from datetime import timedelta
        target = _real_monday() + timedelta(days=2)  # Wednesday, not "today"
        _, commit = _preview_then_confirm(
            active_db, academic, "school_event",
            {"event_type": "modify_bell", "class_name": "Short Break", "minutes": 10,
             "date": target.isoformat()},
        )
    assert commit.get("success") is True, commit
    assert calls["n"] == 0, "a future-day bell change must not reschedule today's rings"
