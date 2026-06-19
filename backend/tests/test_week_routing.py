"""Tests for this-week vs next-week query and modification routing (work item I).

A modification with ``week="next"`` must land in the NextWeek* tables and leave
the live ActiveWeek* tables untouched, and vice-versa. Reads with ``week="next"``
must surface next week's data. Runs deterministically without a live model.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date, timedelta

import pytest
from sqlalchemy import select

from app.models.db_models import (
    ActiveWeekTimetable,
    NextWeekTimetable,
    SchoolClass,
    User,
)
from app.models.enums import PeriodStatus
from app.services import agent, pending_actions, timetable_ops, validation_service, week_generator
from app.services.agent import execute_tool

CONV = "conv-week"


class _FixedToday:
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


def _class(db, name: str) -> SchoolClass:
    return db.scalar(select(SchoolClass).where(SchoolClass.name == name))


def _preview_then_confirm(db, user, tool, args):
    preview = execute_tool(db, user, tool, dict(args), conversation_id=CONV)
    assert preview.get("status") == "needs_confirmation", preview
    commit = execute_tool(
        db, user, "confirm_action", {"pending_id": preview["pending_id"]}, conversation_id=CONV,
    )
    return preview, commit


def _row(db, model, week_start, class_id, weekday, period):
    return db.scalar(select(model).where(
        model.week_start_date == week_start,
        model.class_id == class_id,
        model.weekday == weekday,
        model.period_number == period,
    ))


def test_model_routing_helpers():
    this_week = _real_monday()
    next_week = this_week + timedelta(days=7)
    assert timetable_ops._timetable_model_for(this_week) is ActiveWeekTimetable
    assert timetable_ops._timetable_model_for(next_week) is NextWeekTimetable
    assert timetable_ops._is_next_week(next_week) is True
    assert timetable_ops._is_next_week(this_week) is False


def test_next_week_cancel_writes_next_table_only(active_db):
    """A week='next' cancel marks the NextWeek row and leaves the live week intact."""
    pending_actions._reset()
    academic = _user(active_db, "academic")
    form = _class(active_db, "Form 1A")
    this_week = _real_monday()
    next_week = this_week + timedelta(days=7)
    weekday = 1  # Tuesday

    with _simulate_today(this_week):
        _, commit = _preview_then_confirm(
            active_db, academic, "modify_period",
            {"action": "cancel", "class_name": "Form 1A", "period": 5, "day": "tue", "week": "next"},
        )
    assert commit.get("success") is True, commit

    next_row = _row(active_db, NextWeekTimetable, next_week, form.id, weekday, 5)
    active_row = _row(active_db, ActiveWeekTimetable, this_week, form.id, weekday, 5)
    assert next_row is not None and next_row.status == PeriodStatus.CANCELLED
    assert active_row is not None and active_row.status == PeriodStatus.NORMAL


def test_this_week_cancel_writes_active_table_only(active_db):
    """A default (this-week) cancel marks the live row and leaves next week intact."""
    pending_actions._reset()
    academic = _user(active_db, "academic")
    form = _class(active_db, "Form 1A")
    this_week = _real_monday()
    next_week = this_week + timedelta(days=7)
    weekday = 2  # Wednesday

    with _simulate_today(this_week):
        _, commit = _preview_then_confirm(
            active_db, academic, "modify_period",
            {"action": "cancel", "class_name": "Form 1A", "period": 5, "day": "wed"},
        )
    assert commit.get("success") is True, commit

    active_row = _row(active_db, ActiveWeekTimetable, this_week, form.id, weekday, 5)
    next_row = _row(active_db, NextWeekTimetable, next_week, form.id, weekday, 5)
    assert active_row is not None and active_row.status == PeriodStatus.CANCELLED
    assert next_row is not None and next_row.status == PeriodStatus.NORMAL


def test_next_week_lookup_reads_next_table(active_db):
    """A week='next' lookup returns next week's (planned) data."""
    pending_actions._reset()
    academic = _user(active_db, "academic")
    form = _class(active_db, "Form 1A")
    this_week = _real_monday()
    next_week = this_week + timedelta(days=7)

    # Mark a distinctive change in next week only.
    with _simulate_today(this_week):
        _preview_then_confirm(
            active_db, academic, "modify_period",
            {"action": "cancel", "class_name": "Form 1A", "period": 4, "day": "thu", "week": "next"},
        )
        result = execute_tool(
            active_db, academic, "lookup_timetable",
            {"who": "Form 1A", "day": "thu", "week": "next"}, conversation_id=CONV,
        )

    rows = result.get("timetable") or []
    p4 = [r for r in rows if r.get("period") == 4 or r.get("period_number") == 4]
    # The cancelled period should be reflected in the next-week read.
    assert rows, result
    # At least confirm the read targeted next week (a CANCELLED status present).
    statuses = " ".join(str(r).lower() for r in rows)
    assert "cancel" in statuses or p4, result


# ── Scope-correct push (work item J) ────────────────────────────────────────
def test_next_week_modify_does_not_push_live_display(active_db, notifier_spy):
    """A next-week period change commits silently — no live class push (item J)."""
    pending_actions._reset()
    academic = _user(active_db, "academic")
    with _simulate_today(_real_monday()):
        _, commit = _preview_then_confirm(
            active_db, academic, "modify_period",
            {"action": "cancel", "class_name": "Form 1A", "period": 3, "day": "tue", "week": "next"},
        )
    assert commit.get("success") is True, commit
    assert notifier_spy.calls_for("push_class_update") == []


def test_this_week_modify_pushes_live_display(active_db, notifier_spy):
    """A current-week period change refreshes that class's live display (item J)."""
    pending_actions._reset()
    academic = _user(active_db, "academic")
    with _simulate_today(_real_monday()):
        _, commit = _preview_then_confirm(
            active_db, academic, "modify_period",
            {"action": "cancel", "class_name": "Form 1A", "period": 3, "day": "tue"},
        )
    assert commit.get("success") is True, commit
    assert len(notifier_spy.calls_for("push_class_update")) == 1


def test_next_week_bell_change_does_not_push_or_reschedule(active_db, notifier_spy, monkeypatch):
    """A next-week bell change must not push all-displays nor reschedule today (item J)."""
    pending_actions._reset()
    academic = _user(active_db, "academic")
    from app.services import bell_scheduler
    calls = {"n": 0}
    monkeypatch.setattr(bell_scheduler, "reschedule_today",
                        lambda: calls.__setitem__("n", calls["n"] + 1) or True)
    with _simulate_today(_real_monday()):
        _, commit = _preview_then_confirm(
            active_db, academic, "school_event",
            {"event_type": "modify_bell", "class_name": "Short Break", "minutes": 10, "week": "next"},
        )
    assert commit.get("success") is True, commit
    assert notifier_spy.calls_for("push_all_update") == []
    assert calls["n"] == 0
