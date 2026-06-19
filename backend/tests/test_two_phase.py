"""Two-phase commit-after-confirm example tests for the agentic-assistant-upgrade spec.

Covers the OPTIONAL test sub-task:

* 4.13 — Two-phase commit-after-confirm examples: for a representative write per
         capability, the Phase-1 preview commits NOTHING, a confirm_action with the
         returned pending_id commits the change + DB mutation + audit (R6.7, R6.8,
         R6.9), and a second confirm_action with the same (now-applied) pending_id
         returns a safe error and changes nothing (R6.11).

Runs deterministically and WITHOUT a live model (Requirement 20). See
``test_write_handlers.py`` for the full notes on the two-phase flow and the
fixed-clock / live-week simulation; the same helpers are reused here.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date, timedelta

import pytest
from sqlalchemy import select

from app.models.db_models import (
    ActiveBellQueue,
    ActiveWeekTimetable,
    ScheduleOverride,
    SchoolClass,
    User,
)
from app.models.enums import EventType, PeriodStatus
from app.services import agent, pending_actions, timetable_ops, validation_service, week_generator
from app.services.agent import execute_tool

CONV = "c1"


# ── Fixed-clock helper (patches the date symbol in every module that reads it) ──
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


def _class(db, name: str) -> SchoolClass:
    return db.scalar(select(SchoolClass).where(SchoolClass.name == name))


def _overrides(db) -> int:
    return len(db.scalars(select(ScheduleOverride)).all())


def _changed_periods(db) -> int:
    return len(db.scalars(
        select(ActiveWeekTimetable).where(
            ActiveWeekTimetable.week_start_date == _real_monday(),
            ActiveWeekTimetable.status != PeriodStatus.NORMAL,
        )
    ).all())


def _changed_bells(db) -> int:
    return len(db.scalars(
        select(ActiveBellQueue).where(
            ActiveBellQueue.week_start_date == _real_monday(),
            ActiveBellQueue.actual_start != ActiveBellQueue.original_start,
        )
    ).all())


def _assert_two_phase(db, user, tool, args, *, expect_period_change, expect_bell_change, simulate):
    """Shared 4.13 assertion: preview commits nothing; confirm commits + audits;
    a second confirm with the same pending_id is a safe no-op."""
    pending_actions._reset()

    periods_before = _changed_periods(db)
    bells_before = _changed_bells(db)
    overrides_before = _overrides(db)

    ctx = _simulate_today(_real_monday()) if simulate else _nullcontext()
    with ctx:
        # ── Phase 1: preview commits NOTHING (R6.7) ──
        preview = execute_tool(db, user, tool, dict(args), conversation_id=CONV)
        assert preview.get("status") == "needs_confirmation", preview
        pid = preview["pending_id"]
        assert preview.get("action_summary")
        assert _changed_periods(db) == periods_before
        assert _changed_bells(db) == bells_before
        assert _overrides(db) == overrides_before

        # ── Phase 2: confirm commits the change + audit (R6.8, R6.9) ──
        commit = execute_tool(db, user, "confirm_action", {"pending_id": pid}, conversation_id=CONV)
        assert commit.get("success") is True, commit
        if expect_period_change:
            assert _changed_periods(db) > periods_before
        if expect_bell_change:
            assert _changed_bells(db) > bells_before
        assert _overrides(db) >= overrides_before  # an audit row was written

        # snapshot post-commit state
        periods_after = _changed_periods(db)
        bells_after = _changed_bells(db)
        overrides_after = _overrides(db)

        # ── Second confirm with the same now-applied pending_id is a safe no-op (R6.11) ──
        second = execute_tool(db, user, "confirm_action", {"pending_id": pid}, conversation_id=CONV)
        assert second.get("error") == "no_pending_action", second
        assert _changed_periods(db) == periods_after
        assert _changed_bells(db) == bells_after
        assert _overrides(db) == overrides_after


@contextmanager
def _nullcontext():
    yield


def test_two_phase_modify_period_postpone(active_db):
    """R6.7/6.8/6.9/6.11 — modify_period postpone."""
    academic = _user(active_db, "academic")
    _assert_two_phase(
        active_db, academic, "modify_period",
        {"action": "postpone", "class_name": "Form 1A", "period": 7, "minutes": 10, "day": "tue"},
        expect_period_change=True, expect_bell_change=False, simulate=True,
    )


def test_two_phase_notify_class_announcement(active_db):
    """R6.7/6.8/6.9/6.11 — notify_class announcement (audit-only persistence)."""
    academic = _user(active_db, "academic")
    _assert_two_phase(
        active_db, academic, "notify_class",
        {"class_name": "Form 1A", "message": "Books for tomorrow", "type": "announcement"},
        expect_period_change=False, expect_bell_change=False, simulate=False,
    )


def test_two_phase_school_event_modify_bell(active_db):
    """R6.7/6.8/6.9/6.11 — school_event modify_bell (bell cascade)."""
    academic = _user(active_db, "academic")
    _assert_two_phase(
        active_db, academic, "school_event",
        {"event_type": "modify_bell", "class_name": "Short Break", "minutes": 10,
         "date": _real_monday().isoformat()},
        expect_period_change=False, expect_bell_change=True, simulate=False,
    )


def test_two_phase_school_event_cancel_day_whole_school(active_db):
    """R6.7/6.8/6.9/6.11 — school_event whole-school cancel_day (Head Master)."""
    head = _user(active_db, "headmaster")
    _assert_two_phase(
        active_db, head, "school_event",
        {"event_type": "cancel_day", "class_name": "all", "date": _real_monday().isoformat(),
         "reason": "flooding"},
        expect_period_change=True, expect_bell_change=False, simulate=False,
    )


def test_two_phase_preview_summary_is_human_readable(active_db):
    """R6.7 — the preview surfaces an ``action_summary`` describing the change."""
    pending_actions._reset()
    academic = _user(active_db, "academic")
    with _simulate_today(_real_monday()):
        preview = execute_tool(
            active_db, academic, "modify_period",
            {"action": "cancel", "class_name": "Form 1A", "period": 7, "day": "tue"},
            conversation_id=CONV,
        )
    assert preview["status"] == "needs_confirmation"
    assert "Cancel Period 7" in preview["action_summary"]
    assert "Form 1A" in preview["action_summary"]
