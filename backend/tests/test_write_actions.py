"""Example tests for the NEW write actions added to the assistant:

* modify_period actions: extend / shorten / self_study (two-phase preview→commit)
* notify_class school-wide announcement (class_name='all')

Model-free: the two-phase path is driven directly through ``execute_tool`` +
``confirm_action``. The active week is generated from the base templates and the
current day is simulated as a fixed weekday so validation never trips the
weekend guard.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date

import pytest
from sqlalchemy import select

from app.models.db_models import ActiveWeekTimetable, NextWeekTimetable, SchoolClass, User
from app.models.enums import PeriodStatus, Role
from app.services import agent, pending_actions, week_generator
from app.services.agent import execute_tool

CONV = "conv-write-actions"


@pytest.fixture
def active_db(seeded_db):
    week_generator.generate_active_week(seeded_db, force=True)
    week_generator.generate_next_week(seeded_db, force=True)
    return seeded_db


@pytest.fixture
def academic(active_db) -> User:
    return active_db.scalar(select(User).where(User.role == Role.ACADEMIC_MASTER))


class _FixedToday:
    def __init__(self, d: date) -> None:
        self._d = d

    def today(self) -> date:
        return self._d


@contextmanager
def _simulate_today(d: date):
    original = agent.date
    agent.date = _FixedToday(d)
    try:
        yield
    finally:
        agent.date = original


def _monday() -> date:
    return week_generator.get_week_start()


def _row(db, form_id, weekday, period):
    return db.scalar(
        select(ActiveWeekTimetable).where(
            ActiveWeekTimetable.week_start_date == _monday(),
            ActiveWeekTimetable.class_id == form_id,
            ActiveWeekTimetable.weekday == weekday,
            ActiveWeekTimetable.period_number == period,
        )
    )


def _preview_then_commit(db, user, args):
    pending_actions._reset()
    preview = execute_tool(db, user, "modify_period", args, conversation_id=CONV)
    assert preview.get("status") == "needs_confirmation", preview
    return execute_tool(db, user, "confirm_action", {}, conversation_id=CONV)


def test_extend_period_commits_and_sets_status(active_db, academic):
    form = active_db.scalar(select(SchoolClass).where(SchoolClass.name == "Form 1A"))
    with _simulate_today(_monday()):
        commit = _preview_then_commit(
            active_db, academic,
            {"action": "extend", "class_name": "Form 1A", "period": 1, "minutes": 10, "day": "mon"},
        )
    assert commit.get("success") is True, commit
    row = _row(active_db, form.id, 0, 1)
    assert row.status == PeriodStatus.EXTENDED


def test_shorten_period_commits_and_sets_status(active_db, academic):
    form = active_db.scalar(select(SchoolClass).where(SchoolClass.name == "Form 1A"))
    with _simulate_today(_monday()):
        commit = _preview_then_commit(
            active_db, academic,
            {"action": "shorten", "class_name": "Form 1A", "period": 2, "minutes": 5, "day": "mon"},
        )
    assert commit.get("success") is True, commit
    row = _row(active_db, form.id, 0, 2)
    assert row.status == PeriodStatus.SHORTENED


def test_self_study_commits_and_sets_status(active_db, academic):
    form = active_db.scalar(select(SchoolClass).where(SchoolClass.name == "Form 1A"))
    with _simulate_today(_monday()):
        commit = _preview_then_commit(
            active_db, academic,
            {"action": "self_study", "class_name": "Form 1A", "period": 3, "day": "mon"},
        )
    assert commit.get("success") is True, commit
    row = _row(active_db, form.id, 0, 3)
    assert row.status == PeriodStatus.SELF_STUDY


def test_extend_missing_minutes_is_rejected(active_db, academic):
    with _simulate_today(_monday()):
        res = execute_tool(active_db, academic, "modify_period",
                           {"action": "extend", "class_name": "Form 1A", "period": 4, "day": "mon"},
                           conversation_id=CONV)
    assert res.get("error") == "missing_parameter"
    assert "minutes" in res.get("missing", [])


def test_school_wide_announcement_commits_and_pushes(active_db, academic, notifier_spy):
    pending_actions._reset()
    preview = execute_tool(active_db, academic, "notify_class",
                           {"class_name": "all", "message": "Sports day on Friday"},
                           conversation_id=CONV)
    assert preview.get("status") == "needs_confirmation", preview
    commit = execute_tool(active_db, academic, "confirm_action", {}, conversation_id=CONV)
    assert commit.get("success") is True, commit
    assert "all classes" in commit.get("message", "").lower()
    # School-wide push fired, not a single-class push.
    assert notifier_spy.calls_for("push_all_notification")


# ── Emergency STOP bell ──────────────────────────────────────────────────────
def test_stop_bell_commits_and_pushes_stop(active_db, academic, notifier_spy):
    pending_actions._reset()
    preview = execute_tool(active_db, academic, "school_event",
                           {"event_type": "stop_bell"}, conversation_id=CONV)
    assert preview.get("status") == "needs_confirmation", preview
    commit = execute_tool(active_db, academic, "confirm_action", {}, conversation_id=CONV)
    assert commit.get("success") is True, commit
    assert notifier_spy.calls_for("push_bell_stop")


def test_stop_bell_denied_for_teacher(active_db):
    teacher = active_db.scalar(select(User).where(User.role == Role.TEACHER))
    pending_actions._reset()
    res = execute_tool(active_db, teacher, "school_event",
                       {"event_type": "stop_bell"}, conversation_id=CONV)
    assert res.get("success") is False
    assert "Academic Master" in res.get("reason", "")


# ── move_day (live-table day swap) ───────────────────────────────────────────
def test_move_day_swaps_live_days(active_db, academic):
    form = active_db.scalar(select(SchoolClass).where(SchoolClass.name == "Form 1A"))

    def p1(weekday):
        r = _row(active_db, form.id, weekday, 1)
        return r.subject_id if r else None

    mon_before, wed_before = p1(0), p1(2)
    pending_actions._reset()
    preview = execute_tool(active_db, academic, "school_event",
                           {"event_type": "move_day", "class_name": "Form 1A",
                            "from_day": "mon", "to_day": "wed"}, conversation_id=CONV)
    assert preview.get("status") == "needs_confirmation", preview
    commit = execute_tool(active_db, academic, "confirm_action", {}, conversation_id=CONV)
    assert commit.get("success") is True, commit
    # Period 1 subjects swapped between Monday and Wednesday.
    assert p1(0) == wed_before and p1(2) == mon_before


def test_move_day_missing_to_day_is_rejected(active_db, academic):
    pending_actions._reset()
    res = execute_tool(active_db, academic, "school_event",
                       {"event_type": "move_day", "class_name": "Form 1A", "from_day": "mon"},
                       conversation_id=CONV)
    assert res.get("error") == "missing_parameter"
    assert "to_day" in res.get("missing", [])
