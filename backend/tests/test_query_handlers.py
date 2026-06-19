"""Query-tool handler tests for the agentic-assistant-upgrade spec.

Covers the OPTIONAL test sub-tasks:

* 3.2 — Property 11: Named-weekday lookups are independent of the current day
        (Validates Requirements 8.1).
* 3.3 — Query-tool example tests: one example per query tool against the seeded
        DB (Validates Requirements 5.1–5.9, 9.1, 8.3).

Everything runs deterministically and WITHOUT a live model (Requirement 20):
the language model is never contacted; only the read-only ``execute_tool``
dispatch path and the ``timetable_ops`` query functions are exercised against an
in-memory SQLite database seeded by the real ``app.seed`` routine (the
``seeded_db`` fixture).

NOTE ON THE ACTIVE WEEK
-----------------------
``app.seed.seed`` only builds the *base* templates (``TimetableEntry``,
``BellSlot``). The LIVE ``ActiveWeekTimetable`` / ``ActiveBellQueue`` that the
query handlers read (R9.1) are produced by ``week_generator`` on server startup,
NOT by the seeder. So these tests generate the active + next week explicitly
(``active_db`` fixture) before exercising the lookups, mirroring the runtime.

NOTE ON SIMULATING "TODAY" (Property 11)
----------------------------------------
The handler resolves a named weekday with the pure, current-day-independent
``_day_to_weekday`` map, then turns it into a concrete date via
``_weekday_to_date`` which calls ``date.today()`` internally. There is no
current-day parameter plumbed into the handler, so we inject a simulated "today"
by patching ``agent.date`` (the ``date`` symbol imported into the agent module).

The generated active/next weeks are keyed to the *real* current week, so the
simulated "today" is constrained to the seven days of the real current week
(Mon–Sun, INCLUDING the weekend). For any such simulated day, a named-weekday
lookup resolves to a date that still lands inside the generated active or next
week, so the lookup returns real data while the simulated current day genuinely
varies (including Sat/Sun). This is the documented limitation: we cannot freely
fake an arbitrary calendar date because the live week tables are anchored to the
real current week — but varying the current day across a full week (weekend
included) is sufficient to demonstrate independence.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date, timedelta

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import select

from app.models.db_models import (
    ActiveWeekTimetable,
    SchoolClass,
    Subject,
    TimetableEntry,
    User,
)
from app.models.enums import PeriodStatus
from app.services import agent, week_generator
from app.services.agent import execute_tool

NAMED_WEEKDAYS = ["mon", "tue", "wed", "thu", "fri"]
_NAME_TO_INDEX = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4}


# ── Fixtures ────────────────────────────────────────────────────────────────
@pytest.fixture
def active_db(seeded_db):
    """``seeded_db`` with the live active + next week generated from the base
    templates, exactly as the server does on startup. The query handlers read
    these LIVE tables (R9.1)."""
    week_generator.generate_active_week(seeded_db, force=True)
    week_generator.generate_next_week(seeded_db, force=True)
    return seeded_db


@pytest.fixture
def any_user(seeded_db) -> User:
    """A real seeded user. Query tools are read-only and do not gate on role, so
    any active user works as the requesting user."""
    return seeded_db.scalar(select(User).where(User.username == "admin"))


# ── Simulated-clock helper ──────────────────────────────────────────────────
class _FixedToday:
    """Minimal stand-in for the ``date`` class exposing only ``today()``.

    The named-weekday resolution path only ever calls ``date.today()`` (never the
    ``date(...)`` constructor), so this is a faithful, side-effect-free injection
    of the simulated current day.
    """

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


def _real_monday() -> date:
    """Monday of the REAL current week — the anchor the generated weeks use."""
    return week_generator.get_week_start()


# ── Expected/returned schedule extraction ───────────────────────────────────
def _base_lessons(db, class_name: str, weekday: int) -> dict[int, str]:
    """The base timetable's {period_number: subject_name} for a class on a
    weekday. Both the active and next week are generated from these base entries,
    so this is the ground-truth schedule for that weekday."""
    sc = db.scalar(select(SchoolClass).where(SchoolClass.name == class_name))
    entries = db.scalars(
        select(TimetableEntry).where(
            TimetableEntry.class_id == sc.id,
            TimetableEntry.weekday == weekday,
            TimetableEntry.is_active == True,  # noqa: E712
        )
    ).all()
    out: dict[int, str] = {}
    for e in entries:
        subj = db.get(Subject, e.subject_id)
        out[e.period_number] = subj.name if subj else "?"
    return out


def _returned_lessons(result: dict) -> dict[int, str]:
    """The {period_number: subject_name} of the real (non-free) lesson rows in a
    ``lookup_timetable`` result."""
    out: dict[int, str] = {}
    for row in result.get("timetable", []):
        period = row.get("period")
        subject = row.get("subject")
        if isinstance(period, int) and subject and subject != "Free Period":
            out[period] = subject
    return out


# ════════════════════════════════════════════════════════════════════════════
#  3.2 — PROPERTY 11
# ════════════════════════════════════════════════════════════════════════════
# Feature: agentic-assistant-upgrade, Property 11: Named-weekday lookups are independent of the current day
@settings(
    max_examples=100,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    named_day=st.sampled_from(NAMED_WEEKDAYS),
    current_offset=st.integers(min_value=0, max_value=6),
)
def test_named_weekday_lookup_is_independent_of_current_day(
    active_db, any_user, named_day, current_offset
):
    """Property 11 (Validates Requirements 8.1).

    For any named weekday (Mon–Fri) and any simulated current day across the full
    real current week (Mon–Sun, weekends included), ``lookup_timetable`` returns
    that named weekday's schedule — never the current day's — and the result does
    not change when the simulated current day changes.
    """
    monday = _real_monday()
    sim_today_a = monday + timedelta(days=current_offset)
    # A second, different simulated current day in the same real week, so the
    # named-weekday target still lands in the generated active/next week.
    sim_today_b = monday + timedelta(days=(current_offset + 3) % 7)

    args = {"who": "Form 1A", "day": named_day}

    with _simulate_today(sim_today_a):
        result_a = execute_tool(active_db, any_user, "lookup_timetable", args)
    with _simulate_today(sim_today_b):
        result_b = execute_tool(active_db, any_user, "lookup_timetable", args)

    # 1) The lookup succeeds with a non-empty schedule (not a weekend prompt).
    assert "timetable" in result_a, result_a
    assert result_a["timetable"], "named-weekday lookup should never be empty"

    # 2) Independence: the result is identical regardless of the simulated
    #    current day (two different current days -> same schedule).
    assert result_a == result_b

    # 3) It is genuinely the REQUESTED weekday's schedule (matches the base
    #    timetable for that weekday), proving the named day — not "today" —
    #    drove the lookup.
    weekday = _NAME_TO_INDEX[named_day]
    expected = _base_lessons(active_db, "Form 1A", weekday)
    returned = _returned_lessons(result_a)
    assert expected, "seed should provide a base schedule for every weekday"
    for period, subject in expected.items():
        assert returned.get(period) == subject


# ════════════════════════════════════════════════════════════════════════════
#  3.3 — QUERY-TOOL EXAMPLE TESTS (R5.1–R5.9, 9.1, 8.3)
# ════════════════════════════════════════════════════════════════════════════
def test_lookup_timetable_returns_class_periods(active_db, any_user):
    """R5.1: lookup_timetable for a class returns its periods."""
    monday = _real_monday()
    with _simulate_today(monday):
        result = execute_tool(
            active_db, any_user, "lookup_timetable", {"who": "Form 1A", "day": "mon"}
        )
    assert "timetable" in result and result["timetable"]
    # Real lesson rows with subjects are present.
    assert _returned_lessons(result)


def test_lookup_timetable_reads_from_active_week_source(active_db, any_user):
    """R9.1: timetable reads come from the LIVE ActiveWeekTimetable, not the base
    template. We mutate an active-week row and confirm the change surfaces in the
    lookup (a base-only read could not reflect this)."""
    sc = active_db.scalar(select(SchoolClass).where(SchoolClass.name == "Form 1A"))
    row = active_db.scalar(
        select(ActiveWeekTimetable)
        .where(
            ActiveWeekTimetable.class_id == sc.id,
            ActiveWeekTimetable.weekday == 0,  # Monday
        )
        .order_by(ActiveWeekTimetable.period_number)
    )
    assert row is not None
    row.status = PeriodStatus.CANCELLED
    row.reason = "Active-source probe"
    active_db.commit()

    monday = _real_monday()  # ensure 'mon' resolves into THIS week's active table
    with _simulate_today(monday):
        result = execute_tool(
            active_db, any_user, "lookup_timetable", {"who": "Form 1A", "day": "mon"}
        )

    changed = [r for r in result["timetable"] if r.get("period") == row.period_number]
    assert changed and changed[0]["status"] == "cancelled"


def test_lookup_timetable_weekend_today_asks_for_weekday(active_db, any_user):
    """R8.3: on a weekend, a lookup for 'today' asks the user which weekday."""
    saturday = _real_monday() + timedelta(days=5)
    with _simulate_today(saturday):
        result = execute_tool(
            active_db, any_user, "lookup_timetable", {"who": "Form 1A"}
        )
    assert result == {
        "message": "Today is a weekend. Which day would you like? (Monday-Friday)"
    }


def test_lookup_person_returns_profile(active_db, any_user):
    """R5.2: lookup_person returns a staff profile with contact details."""
    result = execute_tool(active_db, any_user, "lookup_person", {"name": "Mussa"})
    assert "error" not in result
    assert result["name"] == "Mr Mussa Ally"
    assert result["email"] and result["role"]


def test_lookup_subject_returns_teachers(active_db, any_user):
    """R5.3: lookup_subject returns who teaches the subject."""
    result = execute_tool(active_db, any_user, "lookup_subject", {"subject": "Physics"})
    assert "error" not in result
    assert result["subject"] == "Physics"
    assert result["teachers"], "Physics should have at least one teacher"
    assert result["total_teachers"] > 0


def test_school_status_returns_current_period_detail(active_db, any_user):
    """R5.4: school_status reports the live status incl. current-period detail."""
    result = execute_tool(active_db, any_user, "school_status", {})
    assert "current_period_detail" in result
    assert "date" in result and "day" in result


def test_bell_schedule_returns_slots(active_db, any_user):
    """R5.5: bell_schedule returns the daily bell timing slots."""
    result = execute_tool(active_db, any_user, "bell_schedule", {})
    assert "bell_schedule" in result
    slots = result["bell_schedule"]
    assert slots
    assert {"label", "start", "end"} <= set(slots[0].keys())


def test_list_staff_returns_directory(active_db, any_user):
    """R5.6: list_staff returns the staff directory (20 seeded users)."""
    result = execute_tool(active_db, any_user, "list_staff", {})
    assert "staff" in result and result["staff"]
    assert result["total"] == 20
    assert result["total"] == len(result["staff"])


def test_search_info_returns_classes(active_db, any_user):
    """R5.7: search_info('classes') returns the school's classes."""
    result = execute_tool(active_db, any_user, "search_info", {"query": "classes"})
    assert result["type"] == "classes"
    assert result["total"] == 12
    assert len(result["classes"]) == 12


def test_check_availability_reports_free_teachers(active_db, any_user):
    """R5.8: check_availability reports who is free at a period."""
    result = execute_tool(active_db, any_user, "check_availability", {"period": 4})
    assert "available_teachers" in result
    assert "busy_teachers" in result
    assert result["period"] == 4


def test_get_history_returns_records(active_db, any_user):
    """R5.9: get_history returns recent command-log records."""
    result = execute_tool(active_db, any_user, "get_history", {})
    assert "history" in result
    assert isinstance(result["history"], list)
    assert result["total"] == len(result["history"])


# ════════════════════════════════════════════════════════════════════════════
#  NEW QUERY SLOTS — focused-answer parameters (subject / period / date / week),
#  bell day-week, list_changes, class-subjects, subject-in-class, and the
#  executor-error sanitiser. Example tests, model-free.
# ════════════════════════════════════════════════════════════════════════════
def _lessons(result: dict) -> list[dict]:
    return [r for r in result.get("timetable", []) if isinstance(r.get("period"), int)]


def test_subject_filter_returns_only_that_subject(active_db, any_user):
    """A subject term returns only that subject's period(s), not the whole day."""
    with _simulate_today(_real_monday()):
        full = execute_tool(active_db, any_user, "lookup_timetable", {"who": "Form 1A", "day": "mon"})
        subj = _lessons(full)[0]["subject"]
        res = execute_tool(active_db, any_user, "lookup_timetable",
                            {"who": "Form 1A", "day": "mon", "subject": subj})
    assert res.get("timetable"), res
    assert all(subj.lower() in r["subject"].lower() for r in res["timetable"])


def test_subject_filter_no_match_returns_plain_message(active_db, any_user):
    """An absent subject yields a clear 'no … period' message, not a table."""
    with _simulate_today(_real_monday()):
        res = execute_tool(active_db, any_user, "lookup_timetable",
                            {"who": "Form 1A", "day": "mon", "subject": "Underwater Basket Weaving"})
    assert "timetable" not in res
    assert "no" in res.get("message", "").lower()


def test_period_filter_returns_single_period(active_db, any_user):
    """A period number returns just that one period."""
    with _simulate_today(_real_monday()):
        full = execute_tool(active_db, any_user, "lookup_timetable", {"who": "Form 1A", "day": "mon"})
        p = _lessons(full)[0]["period"]
        res = execute_tool(active_db, any_user, "lookup_timetable",
                            {"who": "Form 1A", "day": "mon", "period": p})
    assert res.get("timetable"), res
    assert all(r.get("period") == p for r in res["timetable"])


def test_explicit_date_returns_timetable(active_db, any_user):
    """An explicit YYYY-MM-DD date resolves to that day's timetable."""
    nm = (_real_monday() + timedelta(days=7)).isoformat()  # next Monday
    res = execute_tool(active_db, any_user, "lookup_timetable", {"who": "Form 1A", "date": nm})
    assert res.get("timetable"), res


def test_next_week_named_day_is_not_empty(active_db, any_user):
    """Regression: next-week named-day lookup must return data (no double-roll
    past the generated next-week tables)."""
    with _simulate_today(_real_monday()):
        res = execute_tool(active_db, any_user, "lookup_timetable",
                            {"who": "Form 1A", "day": "mon", "week": "next"})
    assert res.get("timetable"), res


def test_bell_schedule_accepts_day_and_week(active_db, any_user):
    """bell_schedule answers for another day and next week."""
    res = execute_tool(active_db, any_user, "bell_schedule", {"day": "mon", "week": "next"})
    assert res.get("bell_schedule"), res


def test_list_changes_returns_structured_list(active_db, any_user):
    """list_changes returns a changes list + total for a week."""
    res = execute_tool(active_db, any_user, "list_changes", {"week": "this"})
    assert "changes" in res and "total" in res
    assert isinstance(res["changes"], list)


def test_search_info_class_lists_class_subjects(active_db, any_user):
    """search_info with a class lists the subjects that class takes."""
    res = execute_tool(active_db, any_user, "search_info", {"class_name": "Form 1A"})
    assert res.get("class") == "Form 1A"
    assert res.get("subjects") and res.get("total", 0) > 0


def test_lookup_subject_class_filter_restricts_to_class(active_db, any_user):
    """lookup_subject with class_name restricts results to that class."""
    res = execute_tool(active_db, any_user, "lookup_subject",
                       {"subject": "Mathematics", "class_name": "Form 3A"})
    assert "teachers" in res
    assert all(t.get("class") == "Form 3A" for t in res["teachers"])


def test_sanitizer_hides_executor_error_codes():
    """Executor error envelopes are rewritten so no jargon reaches the model;
    human-readable handler errors pass through unchanged."""
    out = agent._sanitize_result_for_model(
        {"error": "missing_parameter", "tool": "check_availability", "missing": ["period"]}
    )
    assert "error" not in out and "tool" not in out and "missing" not in out
    assert "period" in out["note"].lower()

    passthrough = {"error": "No class matching 'X'. Available: Form 1A"}
    assert agent._sanitize_result_for_model(passthrough) == passthrough
