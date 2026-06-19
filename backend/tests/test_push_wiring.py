"""Tasks 9.4–9.7 — push-wiring verification for every real-time producer.

These tests exercise the Phase-2 COMMIT callables in ``app.services.agent`` and
the scheduler ring path in ``app.services.bell_scheduler`` DIRECTLY (mirroring
``test_school_event_push.py``), asserting that the correct ``notifier.push_*``
wrapper fires — and only fires — on a successful commit, never on a rejection.

The ``notifier_spy`` fixture monkeypatches the ``notifier.push_*`` module
attributes; both the agent commit handlers (``notifier.push_class_update`` etc.)
and ``bell_scheduler.ring_bell`` (``notifier.push_bell_ring`` via the imported
``notifier`` module) resolve those attributes at call time, so the recorders
take effect for both producers.

Coverage:
  * 9.4 — Property 8:  Rejected writes change nothing and notify nothing.
  * 9.5 — Property 14: Successful period writes schedule exactly one targeted push.
  * 9.6 — Property 15: Pushed ring events always carry a valid BellPattern.
  * 9.7 — push-wiring example tests across the non-school-event producers
          (notify_class, manage_request, bell rings) plus representative
          school-event confirmations.

Determinism notes:
  * The bell/timetable ops resolve the week from *today* but the weekday from
    the supplied date, so all date-bearing calls target a Monday (school-event)
    or a named weekday that is guaranteed NOT to be today (period writes) so the
    "period already ended" grace check (which only fires when target_date ==
    today) is never tripped, and the weekend guard is bypassed by naming a day.
  * 9.4 generates non-matching class names (the rejection never mutates state,
    so a single shared session/spy stays valid across all Hypothesis examples).
  * 9.5 is parametrized over bounded seeded data (each case gets a *fresh*
    seeded_db + notifier_spy, so the "exactly one push" count is meaningful);
    the period-write input space is small and enumerable, so parametrization is
    used in place of Hypothesis here (documented per task 9.5).
  * 9.6 generates arbitrary pattern strings with Hypothesis (≥100 examples).
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st
from sqlalchemy import select

from app.models.db_models import (
    ActiveBellQueue,
    ActiveWeekTimetable,
    ScheduleOverride,
    SchoolClass,
    User,
)
from app.models.enums import EventType, OverrideStatus
from app.services import agent, bell_scheduler, timetable_ops, validation_service
from app.services.timetable_ops import _get_week_start
from app.services.week_generator import generate_active_week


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

# The only legal ring patterns (models/enums.py :: BellPattern) — R13.4 / R19.
VALID_PATTERNS = {"SINGLE", "DOUBLE", "LONG", "MELODY", "CONTINUOUS"}


# ── helpers ──────────────────────────────────────────────────────────────────
def _user(db, username: str) -> User:
    return db.scalar(select(User).where(User.username == username))


def _weekday_date() -> str:
    """A guaranteed weekday (Monday) inside the active week, as ISO text."""
    return _get_week_start(date.today()).isoformat()


def _safe_weekday_name() -> str:
    """A weekday name guaranteed to differ from *today's* weekday.

    `modify_period` resolves a named day to a date; choosing a day that is never
    today keeps target_date != date.today(), which (a) skips the "already ended"
    grace check and (b) is always Mon–Fri so validation's weekend stage passes —
    regardless of when the suite runs (incl. weekends).
    """
    return "Tuesday" if date.today().weekday() == 0 else "Monday"


def _snapshot_timetable(db) -> dict:
    """Mutable fields of every ActiveWeekTimetable row, keyed by id."""
    rows = db.scalars(select(ActiveWeekTimetable)).all()
    return {
        r.id: (r.status, r.actual_start_time, r.actual_end_time, r.reason, r.modified_by)
        for r in rows
    }


def _snapshot_bell_queue(db) -> dict:
    """Mutable fields of every ActiveBellQueue row, keyed by id."""
    rows = db.scalars(select(ActiveBellQueue)).all()
    return {
        r.id: (r.actual_start, r.actual_end, r.reason, r.modified_by, r.is_active)
        for r in rows
    }


# ══════════════════════════════════════════════════════════════════════════════
#  9.4 — Property 8: Rejected writes change nothing and notify nothing (R7.1/7.2/11.5)
# ══════════════════════════════════════════════════════════════════════════════
# Feature: agentic-assistant-upgrade, Property 8: Rejected writes change nothing
# and notify nothing.
#
# Validates: Requirements 7.1, 7.2, 11.5
#
# A period write forced to validation-reject must (a) return success=false with a
# reason, (b) leave ActiveWeekTimetable / ActiveBellQueue byte-for-byte unchanged,
# and (c) schedule zero pushes. Rejections never mutate, so a single shared
# seeded_db/notifier_spy is valid across all Hypothesis examples.
def test_rejected_period_writes_change_nothing_and_notify_nothing(seeded_db, notifier_spy):
    generate_active_week(seeded_db, force=True)
    academic = _user(seeded_db, "academic")
    baseline_tt = _snapshot_timetable(seeded_db)
    baseline_bell = _snapshot_bell_queue(seeded_db)
    assert baseline_tt, "active week timetable should be populated"
    assert baseline_bell, "active bell queue should be populated"

    # Class names prefixed so they can never be a substring of a real class
    # (validation uses ilike('%name%')); guarantees a "no class found" rejection.
    bad_class = st.text(alphabet=st.characters(min_codepoint=65, max_codepoint=90), min_size=1, max_size=6)

    @given(suffix=bad_class, action=st.sampled_from(["cancel", "postpone", "swap"]))
    @settings(max_examples=120, deadline=None,
              suppress_health_check=[HealthCheck.function_scoped_fixture])
    def _check(suffix: str, action: str) -> None:
        args = {
            "action": action,
            "class_name": f"ZZZ{suffix}",  # never matches a seeded class
            "period": 1,
            "minutes": 10,      # satisfies postpone's conditional-required
            "swap_with": 2,     # satisfies swap's conditional-required
            "day": _safe_weekday_name(),
            "reason": "forced rejection",
        }
        result = agent._h_modify_period_commit(seeded_db, academic, args)

        assert result.get("success") is False, result
        assert result.get("reason"), "a rejection must carry a human-readable reason"
        # Nothing committed to the live tables (R7.1, R7.2).
        assert _snapshot_timetable(seeded_db) == baseline_tt
        assert _snapshot_bell_queue(seeded_db) == baseline_bell
        # Nothing pushed (R11.5).
        assert notifier_spy.count == 0

    _check()


def test_rejected_period_write_unassigned_teacher_is_silent(seeded_db, notifier_spy):
    """Example: a Teacher modifying a subject they don't teach is rejected and
    silent (R7.1/R7.2/R11.5). `mussa` teaches MATH/PHY only, so an ENG period in
    Form 1A trips the assignment check — deterministically, no weekday dependence
    (validation rejects at the RBAC stage before any timing check)."""
    generate_active_week(seeded_db, force=True)
    mussa = _user(seeded_db, "mussa")
    baseline_tt = _snapshot_timetable(seeded_db)
    baseline_bell = _snapshot_bell_queue(seeded_db)

    result = agent._h_modify_period_commit(
        seeded_db, mussa,
        {"action": "cancel", "class_name": "Form 1A", "subject": "ENG",
         "period": 1, "day": _safe_weekday_name(), "reason": "not my subject"},
    )

    assert result.get("success") is False
    assert result.get("reason")
    assert _snapshot_timetable(seeded_db) == baseline_tt
    assert _snapshot_bell_queue(seeded_db) == baseline_bell
    assert notifier_spy.count == 0


# ══════════════════════════════════════════════════════════════════════════════
#  9.5 — Property 14: Successful period writes schedule exactly one targeted push
# ══════════════════════════════════════════════════════════════════════════════
# Feature: agentic-assistant-upgrade, Property 14: Successful period writes
# schedule exactly one targeted push.
#
# Validates: Requirements 11.1, 14.1
#
# The period-write input space (class × action) is small and enumerable, so this
# property is exercised by parametrization over bounded seeded data (each case
# gets a fresh seeded_db + notifier_spy, so the "exactly one push" count is
# meaningful). An authorized successful modify_period commit must schedule
# exactly one push_class_update, targeting that class, and no other push.
@pytest.mark.parametrize(
    "class_name, action, period, minutes",
    [
        ("Form 1A", "cancel", 1, None),
        ("Form 2B", "cancel", 2, None),
        ("Form 3C", "cancel", 3, None),
        ("Form 1A", "postpone", 4, 10),  # P4→P5 has a break gap, so no overlap
    ],
)
def test_successful_period_write_schedules_one_targeted_push(
    seeded_db, notifier_spy, class_name, action, period, minutes
):
    generate_active_week(seeded_db, force=True)
    academic = _user(seeded_db, "academic")  # Academic Master bypasses assignment check

    args = {
        "action": action,
        "class_name": class_name,
        "period": period,
        "day": "tue",  # not the pinned "today" (Monday) → this week, never "already ended"
        "reason": "push wiring check",
    }
    if minutes is not None:
        args["minutes"] = minutes

    # Pin "today" to Monday so "tue" resolves to a date in THIS week (a bare
    # weekday otherwise resolves forward into next week when today is past it,
    # which item J intentionally commits without a live push).
    with _simulate_today(_get_week_start(date.today())):
        result = agent._h_modify_period_commit(seeded_db, academic, args)

    assert result.get("success") is True, result
    calls = notifier_spy.calls_for("push_class_update")
    assert len(calls) == 1, f"expected exactly one push_class_update, got {notifier_spy.calls}"
    assert calls[0]["args"][0] == class_name
    # No other push of any kind fired.
    assert notifier_spy.count == 1


# ══════════════════════════════════════════════════════════════════════════════
#  9.6 — Property 15: Pushed ring events always carry a valid pattern (R13.4)
# ══════════════════════════════════════════════════════════════════════════════
# Feature: agentic-assistant-upgrade, Property 15: Pushed ring events always
# carry a valid pattern.
#
# Validates: Requirements 13.4
#
# Both ring producers — the scheduler ring path and the manual-ring commit — must
# clamp ANY pattern input (including "weird"/lowercase/garbage) to one of the
# five canonical BellPattern members before pushing. Arbitrary pattern strings
# are generated with Hypothesis (≥100 examples).
_pattern_strategy = st.one_of(
    st.sampled_from(sorted(VALID_PATTERNS)),
    st.sampled_from(["single", "double", "weird", "", "Melody", "LONGISH", "xx"]),
    st.text(max_size=12),
)


def test_pushed_ring_pattern_is_always_valid(seeded_db, notifier_spy):
    academic = _user(seeded_db, "academic")  # manual ring needs Academic Master+

    @given(pattern=_pattern_strategy)
    @settings(max_examples=150, deadline=None,
              suppress_health_check=[HealthCheck.function_scoped_fixture])
    def _check(pattern: str) -> None:
        # ── scheduler ring path ──────────────────────────────────────────
        # bell_scheduler.ring_bell(slot_label, pattern, kind) → notifier.push_bell_ring
        bell_scheduler.ring_bell("Period 1", pattern, "LESSON")
        sched_calls = notifier_spy.calls_for("push_bell_ring")
        assert sched_calls, "scheduler ring should schedule a push_bell_ring"
        assert sched_calls[-1]["args"][0] in VALID_PATTERNS

        # ── manual ring commit path ──────────────────────────────────────
        result = agent._h_ring_bell_commit(seeded_db, academic, {"pattern": pattern})
        assert result.get("success") is True
        manual_calls = notifier_spy.calls_for("push_bell_ring")
        assert manual_calls[-1]["args"][0] in VALID_PATTERNS

    _check()


# ══════════════════════════════════════════════════════════════════════════════
#  9.7 — push-wiring example tests (notifier spied)
# ══════════════════════════════════════════════════════════════════════════════
# Focus: the non-school-event producers (notify_class, manage_request, bell
# rings), plus a couple of representative school-event confirmations. The full
# school-event matrix lives in test_school_event_push.py.

def test_notify_class_announcement_pushes_class_notification(seeded_db, notifier_spy):
    """announcement commit → push_class_notification (R11.2)."""
    academic = _user(seeded_db, "academic")
    msg = "Exam moved to the hall."
    result = agent._h_notify_class_commit(
        seeded_db, academic,
        {"type": "announcement", "class_name": "Form 1A", "message": msg},
    )
    assert result.get("success") is True
    calls = notifier_spy.calls_for("push_class_notification")
    assert len(calls) == 1
    assert calls[0]["args"][0] == "Form 1A"
    assert calls[0]["args"][1] == msg
    assert notifier_spy.count == 1


def test_manage_request_approve_pushes_class_update(seeded_db, notifier_spy):
    """approve commit → push_class_update, deriving the class from the approved
    override (R11.3). A PENDING substitute override is created directly so the
    approval is deterministic and free of any weekday dependency."""
    academic = _user(seeded_db, "academic")
    teacher = _user(seeded_db, "mussa")
    cls = seeded_db.scalar(select(SchoolClass).where(SchoolClass.name == "Form 1A"))

    override = ScheduleOverride(
        event_type=EventType.REQUEST_SUBSTITUTE, status=OverrideStatus.PENDING,
        target_date=date.today(), class_id=cls.id, period_number=1,
        message="cover please", created_by=teacher.id,
    )
    seeded_db.add(override)
    seeded_db.commit()

    result = agent._h_manage_request_commit(
        seeded_db, academic, {"action": "approve", "request_id": override.id},
    )
    assert result.get("success") is True
    calls = notifier_spy.calls_for("push_class_update")
    assert len(calls) == 1
    assert calls[0]["args"][0] == "Form 1A"
    assert notifier_spy.count == 1


def test_manage_request_request_pushes_class_update_on_success(seeded_db, notifier_spy):
    """request commit → push_class_update on success (R11.3). request_substitute
    validates against *today*, so it succeeds only on a weekday; the push wiring
    is asserted to match the outcome either way (success ⇒ one targeted push;
    weekend rejection ⇒ silence), keeping the test deterministic."""
    academic = _user(seeded_db, "academic")
    result = agent._h_manage_request_commit(
        seeded_db, academic,
        {"action": "request", "class_name": "Form 1A", "period": 1, "reason": "sick"},
    )
    calls = notifier_spy.calls_for("push_class_update")
    if result.get("success") is True:
        assert len(calls) == 1
        assert calls[0]["args"][0] == "Form 1A"
        assert notifier_spy.count == 1
    else:
        # Weekend rejection — nothing committed, nothing pushed (R11.5).
        assert result.get("reason")
        assert notifier_spy.count == 0


def test_scheduler_ring_pushes_bell_ring(seeded_db, notifier_spy):
    """scheduled ring fires → push_bell_ring (R13.1)."""
    bell_scheduler.ring_bell("Period 1", "SINGLE", "LESSON")
    calls = notifier_spy.calls_for("push_bell_ring")
    assert len(calls) == 1
    assert calls[0]["args"][0] == "SINGLE"
    assert notifier_spy.count == 1


def test_manual_ring_commit_pushes_bell_ring(seeded_db, notifier_spy):
    """manual ring commit → push_bell_ring (R13.2)."""
    academic = _user(seeded_db, "academic")
    result = agent._h_ring_bell_commit(seeded_db, academic, {"pattern": "DOUBLE"})
    assert result.get("success") is True
    calls = notifier_spy.calls_for("push_bell_ring")
    assert len(calls) == 1
    assert calls[0]["args"][0] == "DOUBLE"
    assert notifier_spy.count == 1


def test_simultaneous_scheduled_and_manual_rings_push_twice(seeded_db, notifier_spy):
    """Scheduled and manual rings push independently, so two simultaneous
    triggers yield two recorded push_bell_ring calls (R13.3)."""
    academic = _user(seeded_db, "academic")
    bell_scheduler.ring_bell("Period 1", "SINGLE", "LESSON")
    result = agent._h_ring_bell_commit(seeded_db, academic, {"pattern": "DOUBLE"})
    assert result.get("success") is True

    calls = notifier_spy.calls_for("push_bell_ring")
    assert len(calls) == 2
    assert {c["args"][0] for c in calls} == {"SINGLE", "DOUBLE"}
    assert notifier_spy.count == 2


# ── representative school-event confirmations (full matrix in test_school_event_push.py) ──
def test_school_event_modify_bell_pushes_all_update(seeded_db, notifier_spy):
    """modify_bell cascade commit → push_all_update (R11.4)."""
    generate_active_week(seeded_db, force=True)
    academic = _user(seeded_db, "academic")
    result = agent._h_school_event_commit(
        seeded_db, academic,
        {"event_type": "modify_bell", "class_name": "Short Break",
         "minutes": 10, "date": _weekday_date(), "reason": "shorten break"},
    )
    assert result.get("success") is True
    assert len(notifier_spy.calls_for("push_all_update")) == 1
    assert len(notifier_spy.calls_for("push_bell_update")) == 1
    assert notifier_spy.count == 2


def test_school_event_early_closure_pushes_all_notification_emergency(seeded_db, notifier_spy):
    """early_closure commit → push_all_notification with emergency=True (R12.2/R12.3)."""
    head = _user(seeded_db, "headmaster")
    result = agent._h_school_event_commit(
        seeded_db, head,
        {"event_type": "early_closure", "date": _weekday_date(),
         "reason": "Storm — closing at noon"},
    )
    assert result.get("success") is True
    calls = notifier_spy.calls_for("push_all_notification")
    assert len(calls) == 1
    assert calls[0]["args"][0] == "Storm — closing at noon"
    assert calls[0]["kwargs"].get("emergency") is True
    assert notifier_spy.count == 1
