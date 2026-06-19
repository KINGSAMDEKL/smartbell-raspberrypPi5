"""Task 9.2 verification — school-wide pushes from the `school_event` COMMIT path.

These tests exercise the `_h_school_event_commit` handler in `app.services.agent`
directly (the Phase-2 commit), asserting that the correct `notifier.push_*`
wrapper fires ONLY on a successful commit and never on a rejection. The
`notifier_spy` fixture monkeypatches the `notifier.push_*` module attributes,
which is exactly the call style the commit handler uses (`notifier.push_all_update`
etc.), so the recorders take effect.

Validates: Requirements 11.4, 11.6, 12.1, 12.2, 12.3
"""
from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import select

from app.models.db_models import User
from app.services import agent
from app.services.timetable_ops import _get_week_start


def _user(db, username: str) -> User:
    return db.scalar(select(User).where(User.username == username))


def _weekday_date() -> str:
    """A guaranteed weekday (Monday) inside the active week, as ISO text.

    Bell/timetable ops resolve the week from today but the weekday from the
    supplied date, so a Monday keeps the commit deterministic regardless of
    when the suite runs (no weekend guard trip)."""
    return _get_week_start(date.today()).isoformat()


def test_modify_bell_success_pushes_all_update(seeded_db, notifier_spy):
    # modify_bell reads the live ActiveBellQueue, which is generated from the
    # base skeleton on startup; generate it here so the slot lookup resolves.
    from app.services.week_generator import generate_active_week
    generate_active_week(seeded_db, force=True)

    academic = _user(seeded_db, "academic")
    result = agent._h_school_event_commit(
        seeded_db,
        academic,
        {"event_type": "modify_bell", "class_name": "Short Break",
         "minutes": 10, "date": _weekday_date(), "reason": "shorten break"},
    )
    assert result.get("success") is True
    assert len(notifier_spy.calls_for("push_all_update")) == 1
    # modify_bell also nudges the bell-monitor pages to re-arm their auto-ring (D).
    assert len(notifier_spy.calls_for("push_bell_update")) == 1
    assert notifier_spy.count == 2


def test_cancel_day_whole_school_success_pushes_all_update(seeded_db, notifier_spy):
    head = _user(seeded_db, "headmaster")
    result = agent._h_school_event_commit(
        seeded_db,
        head,
        {"event_type": "cancel_day", "class_name": "all",
         "date": _weekday_date(), "reason": "flooding"},
    )
    assert result.get("success") is True
    assert len(notifier_spy.calls_for("push_all_update")) == 1
    assert notifier_spy.count == 1


def test_cancel_day_single_class_success_pushes_class_update(seeded_db, notifier_spy):
    academic = _user(seeded_db, "academic")
    result = agent._h_school_event_commit(
        seeded_db,
        academic,
        {"event_type": "cancel_day", "class_name": "Form 1A",
         "date": _weekday_date(), "reason": "trip"},
    )
    assert result.get("success") is True
    calls = notifier_spy.calls_for("push_class_update")
    assert len(calls) == 1
    assert calls[0]["args"][0] == "Form 1A"
    assert notifier_spy.count == 1


def test_early_closure_success_pushes_all_notification_emergency(seeded_db, notifier_spy):
    head = _user(seeded_db, "headmaster")
    result = agent._h_school_event_commit(
        seeded_db,
        head,
        {"event_type": "early_closure", "date": _weekday_date(),
         "reason": "Storm approaching — closing at noon"},
    )
    assert result.get("success") is True
    calls = notifier_spy.calls_for("push_all_notification")
    assert len(calls) == 1
    assert calls[0]["args"][0] == "Storm approaching — closing at noon"
    assert calls[0]["kwargs"].get("emergency") is True
    assert notifier_spy.count == 1


def test_holiday_success_pushes_all_notification_non_emergency(seeded_db, notifier_spy):
    head = _user(seeded_db, "headmaster")
    result = agent._h_school_event_commit(
        seeded_db,
        head,
        {"event_type": "holiday", "date": _weekday_date(),
         "reason": "Public holiday"},
    )
    assert result.get("success") is True
    calls = notifier_spy.calls_for("push_all_notification")
    assert len(calls) == 1
    assert calls[0]["args"][0] == "Public holiday"
    assert calls[0]["kwargs"].get("emergency") is False
    assert notifier_spy.count == 1


def test_rejected_event_pushes_nothing(seeded_db, notifier_spy):
    """A teacher attempting a holiday is rejected -> zero pushes (R11.6/R11.5)."""
    teacher = _user(seeded_db, "mussa")
    result = agent._h_school_event_commit(
        seeded_db,
        teacher,
        {"event_type": "holiday", "date": _weekday_date(), "reason": "nope"},
    )
    assert result.get("success") is False
    assert notifier_spy.count == 0
