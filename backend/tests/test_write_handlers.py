"""Write-tool handler tests for the agentic-assistant-upgrade spec.

Covers the OPTIONAL test sub-tasks (Task 4):

* 4.2  — Property 7:  Authorized period write persists to the active week + audit (6.9, 9.2, 9.4)
* 4.3  — Property 9:  Under-ranked roles denied with the required role named (7.3)
* 4.4  — Property 12: Weekend writes targeting "today" are deferred safely (8.2)
* 4.6  — Property 10: Bell-duration changes cascade by a uniform delta (9.3)
* 4.7  — Action-tool example tests: per-capability preview→confirm success + DB
          mutation (6.1-6.6), announcement persists a CLASS_ANNOUNCEMENT override
          (6.9), and a rejected write writes a REJECTED CommandLog entry (7.4)
* 4.11 — Property 20: A write preview commits nothing and pushes nothing (6.7, 6.10, 11.6)
* 4.12 — Property 21: Confirming expired/applied/unknown pending action is safe (6.11, 6.13)

Everything runs deterministically and WITHOUT a live model (Requirement 20): the
language model is never contacted. We exercise the real ``execute_tool``
two-phase preview/confirm path (and the write handlers it dispatches) against an
in-memory SQLite DB seeded by the real ``app.seed`` routine and made live with
``week_generator`` (mirroring server startup).

TWO-PHASE FLOW (design Thrust 1.B.2)
------------------------------------
A write tool call via ``execute_tool`` returns
``{"status":"needs_confirmation","pending_id":...,"action_summary":...}`` and
commits NOTHING. The commit happens via a follow-up
``execute_tool(db, user, 'confirm_action', {'pending_id': pid}, conversation_id=<same conv>)``;
``execute_tool`` injects the ``conversation_id`` into the confirm args so the
preview's stored PendingAction is consumed from the originating chat. We use a
consistent conversation id (``"c1"``) across preview+confirm.

SIMULATING "TODAY" / STAYING IN THE LIVE WEEK
---------------------------------------------
``week_generator`` anchors the live ActiveWeek*/ActiveBellQueue tables to the
REAL current week (Monday = ``week_generator.get_week_start()``). To target an
in-week weekday so the weekend guard never trips AND the period-ended grace
check is skipped, we patch the ``date`` symbol in ``agent`` (drives named-day
resolution), ``validation_service`` (drives the "already ended"/weekend checks)
and ``timetable_ops`` (drives the week-start lookup) to a fixed Monday of the
real current week, and target a LATER weekday (Tue–Thu). Since the resolved
target date then differs from the (patched) "today", the period-ended check is
skipped, making the writes deterministic regardless of the day the suite runs.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, time, timedelta

import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st
from sqlalchemy import select

from app.models.db_models import (
    ActiveBellQueue,
    ActiveWeekTimetable,
    CommandLog,
    ScheduleOverride,
    SchoolClass,
    User,
)
from app.models.enums import CommandResult, EventType, OverrideStatus, PeriodStatus
from app.services import agent, pending_actions, timetable_ops, validation_service, week_generator
from app.services.agent import execute_tool

CONV = "c1"
DAY_INDEX = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4}


# ── Simulated-clock helper (patches the date symbol in every module that reads it) ──
class _FixedToday:
    """Stand-in for ``date`` exposing only ``today()`` (returns a real ``date``)."""

    def __init__(self, d: date) -> None:
        self._d = d

    def today(self) -> date:
        return self._d


@contextmanager
def _simulate_today(d: date):
    """Patch ``agent.date`` / ``validation_service.date`` / ``timetable_ops.date``.

    All three read ``date.today()`` for current-day decisions; patching them in
    lockstep makes the whole write path see ``d`` as "today" without touching the
    real clock or the live week tables (which stay anchored to the real week).
    """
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


@contextmanager
def _simulate_now(when: datetime):
    """Pin the wall-clock used by validation's "already ended" check.

    ``_simulate_today`` only patches ``date.today()``; the grace check in
    ``validate_teacher_action`` reads ``datetime.now()``. Pinning it to an
    early-morning time keeps later periods in the future so time-of-day never
    makes the suite flaky.
    """
    class _Clock:
        @staticmethod
        def now():
            return when

        @staticmethod
        def combine(d, t):
            return datetime.combine(d, t)

    orig = validation_service.datetime
    validation_service.datetime = _Clock
    try:
        yield
    finally:
        validation_service.datetime = orig


def _real_monday() -> date:
    """Monday of the REAL current week — the anchor the generated weeks use."""
    return week_generator.get_week_start()


# ── Fixtures ────────────────────────────────────────────────────────────────
@pytest.fixture
def active_db(seeded_db):
    """``seeded_db`` with the live active + next week generated (as on startup)."""
    week_generator.generate_active_week(seeded_db, force=True)
    week_generator.generate_next_week(seeded_db, force=True)
    return seeded_db


def _user(db, username: str) -> User:
    return db.scalar(select(User).where(User.username == username))


def _class(db, name: str) -> SchoolClass:
    return db.scalar(select(SchoolClass).where(SchoolClass.name == name))


def _fresh(db) -> None:
    """Reset live write-state for a clean slate between Hypothesis examples.

    The ``seeded_db``/``active_db`` fixtures are function-scoped and reused across
    every Hypothesis example, so writes would otherwise accumulate (e.g. an
    applied override would trip the validator's "already an active change" guard
    on a later example). We clear the audit/log tables, regenerate the live week,
    and reset the in-memory pending-action store.
    """
    db.rollback()
    db.query(ScheduleOverride).delete()
    db.query(CommandLog).delete()
    db.commit()
    week_generator.generate_active_week(db, force=True)
    pending_actions._reset()


def _active_row(db, class_id: int, weekday: int, period: int):
    return db.scalar(
        select(ActiveWeekTimetable).where(
            ActiveWeekTimetable.week_start_date == _real_monday(),
            ActiveWeekTimetable.class_id == class_id,
            ActiveWeekTimetable.weekday == weekday,
            ActiveWeekTimetable.period_number == period,
        )
    )


def _preview_then_confirm(db, user, tool, args) -> tuple[dict, dict]:
    """Run Phase-1 preview and Phase-2 confirm with a consistent conversation id."""
    preview = execute_tool(db, user, tool, dict(args), conversation_id=CONV)
    assert preview.get("status") == "needs_confirmation", preview
    pid = preview["pending_id"]
    commit = execute_tool(db, user, "confirm_action", {"pending_id": pid}, conversation_id=CONV)
    return preview, commit


# ════════════════════════════════════════════════════════════════════════════
#  4.2 — PROPERTY 7: authorized period write persists to active week + audit
# ════════════════════════════════════════════════════════════════════════════
# Feature: agentic-assistant-upgrade, Property 7: Authorized period write persists to the active week with an audit record
@settings(
    max_examples=100,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    action=st.sampled_from(["postpone", "cancel", "swap"]),
    named_day=st.sampled_from(["tue", "wed", "thu"]),
    minutes=st.integers(min_value=5, max_value=30),
)
def test_authorized_period_write_persists_with_audit(active_db, action, named_day, minutes):
    """Property 7 (Validates 6.9, 9.2, 9.4).

    A valid, authorized period write by the Academic Master, after preview→confirm,
    is reflected in the matching ActiveWeekTimetable row (status + shifted times for
    postpone) and a ScheduleOverride audit record exists.
    """
    _fresh(active_db)
    academic = _user(active_db, "academic")  # rank 3 — owns the timetable, no assignment gate
    form = _class(active_db, "Form 1A")
    weekday = DAY_INDEX[named_day]
    period = 7  # 12:20–13:00; next lesson is P8 at 14:00 (60-min gap) → postpone ≤30 safe

    args = {"action": action, "class_name": "Form 1A", "period": period, "day": named_day}
    if action == "postpone":
        args["minutes"] = minutes
    if action == "swap":
        args["swap_with"] = 8

    with _simulate_today(_real_monday()):
        before = _active_row(active_db, form.id, weekday, period)
        orig_start, orig_end = before.original_start_time, before.original_end_time
        assert before.status == PeriodStatus.NORMAL

        _, commit = _preview_then_confirm(active_db, academic, "modify_period", args)

    assert commit.get("success") is True, commit

    row = _active_row(active_db, form.id, weekday, period)
    if action == "postpone":
        assert row.status == PeriodStatus.POSTPONED
        exp_start = (datetime.combine(date.today(), orig_start) + timedelta(minutes=minutes)).time()
        exp_end = (datetime.combine(date.today(), orig_end) + timedelta(minutes=minutes)).time()
        assert row.actual_start_time == exp_start
        assert row.actual_end_time == exp_end
        ev = EventType.POSTPONE
    elif action == "cancel":
        assert row.status == PeriodStatus.CANCELLED
        ev = EventType.CANCEL
    else:  # swap
        assert row.status == PeriodStatus.SWAPPED
        other = _active_row(active_db, form.id, weekday, 8)
        assert other.status == PeriodStatus.SWAPPED
        ev = EventType.SWAP

    target_date = _real_monday() + timedelta(days=weekday)
    override = active_db.scalar(
        select(ScheduleOverride).where(
            ScheduleOverride.event_type == ev,
            ScheduleOverride.class_id == form.id,
            ScheduleOverride.period_number == period,
            ScheduleOverride.target_date == target_date,
            ScheduleOverride.status == OverrideStatus.APPLIED,
        )
    )
    assert override is not None, "an audit ScheduleOverride must exist for the committed write"


# ════════════════════════════════════════════════════════════════════════════
#  4.3 — PROPERTY 9: under-ranked roles denied with the required role named
# ════════════════════════════════════════════════════════════════════════════
# Each admin action names the minimum role; an under-ranked user must be denied
# at PREVIEW (so no PendingAction is ever created) with that role named.
_ADMIN_ACTIONS = [
    {"tool": "ring_bell", "args": {"pattern": "SINGLE"},
     "required_phrase": "Academic Master", "min_rank": 3},
    {"tool": "assign_teacher",
     "args": {"teacher_name": "Mussa", "subject": "Mathematics", "class_name": "Form 1A"},
     "required_phrase": "Academic Master", "min_rank": 3},
    {"tool": "school_event", "args": {"event_type": "holiday", "reason": "test"},
     "required_phrase": "Head Master", "min_rank": 4},
]
# rank -> a seeded under-ranked username
_RANK_USER = {1: "mussa", 2: "neema", 3: "academic"}


# Feature: agentic-assistant-upgrade, Property 9: Under-ranked roles are denied with the required role named
@settings(
    max_examples=100,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    action_idx=st.integers(min_value=0, max_value=len(_ADMIN_ACTIONS) - 1),
    rank=st.sampled_from(sorted(_RANK_USER)),
)
def test_under_ranked_roles_denied_naming_required_role(active_db, notifier_spy, action_idx, rank):
    """Property 9 (Validates 7.3).

    A requesting user whose rank is below the action's minimum is denied with a
    permission result naming the required role; no PendingAction is created, no
    audit row is written, and nothing is pushed.
    """
    spec = _ADMIN_ACTIONS[action_idx]
    assume(rank < spec["min_rank"])  # only under-ranked users
    _fresh(active_db)
    user = _user(active_db, _RANK_USER[rank])
    baseline_pushes = notifier_spy.count
    overrides_before = active_db.scalar(select(ScheduleOverride).where(ScheduleOverride.id != None))

    result = execute_tool(active_db, user, spec["tool"], dict(spec["args"]), conversation_id=CONV)

    # Denied — never a confirmable preview (so no PendingAction was created).
    assert result.get("status") != "needs_confirmation", result
    assert result.get("success") is False, result
    assert spec["required_phrase"] in result.get("reason", ""), result

    # No state changed and nothing pushed.
    assert notifier_spy.count == baseline_pushes
    overrides_after = active_db.scalar(select(ScheduleOverride).where(ScheduleOverride.id != None))
    assert overrides_after == overrides_before  # both None on a fresh slate


# ════════════════════════════════════════════════════════════════════════════
#  4.4 — PROPERTY 12: weekend writes targeting "today" are deferred safely
# ════════════════════════════════════════════════════════════════════════════
# Feature: agentic-assistant-upgrade, Property 12: Weekend writes targeting "today" are deferred safely
@settings(
    max_examples=100,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    weekend_offset=st.sampled_from([5, 6]),  # Saturday, Sunday
    day_arg=st.sampled_from([None, "today"]),
    action=st.sampled_from(["cancel", "postpone"]),
)
def test_weekend_write_targeting_today_is_deferred(active_db, notifier_spy, weekend_offset, day_arg, action):
    """Property 12 (Validates 8.2).

    On a weekend with the day unspecified or "today", a period write returns the
    "specify a weekday" prompt and leaves ActiveWeekTimetable unchanged.
    """
    _fresh(active_db)
    academic = _user(active_db, "academic")
    form = _class(active_db, "Form 1A")
    weekend_day = _real_monday() + timedelta(days=weekend_offset)
    baseline_pushes = notifier_spy.count

    args = {"action": action, "class_name": "Form 1A", "period": 7}
    if action == "postpone":
        args["minutes"] = 10
    if day_arg is not None:
        args["day"] = day_arg

    with _simulate_today(weekend_day):
        result = execute_tool(active_db, academic, "modify_period", args, conversation_id=CONV)

    # The weekday-prompt is returned (not a confirmable preview).
    assert result.get("status") != "needs_confirmation", result
    assert result.get("success") is False, result
    assert "weekday" in result.get("reason", "").lower(), result

    # ActiveWeekTimetable unchanged: every row for the class on every weekday is NORMAL.
    changed = active_db.scalar(
        select(ActiveWeekTimetable).where(
            ActiveWeekTimetable.week_start_date == _real_monday(),
            ActiveWeekTimetable.class_id == form.id,
            ActiveWeekTimetable.status != PeriodStatus.NORMAL,
        )
    )
    assert changed is None
    assert notifier_spy.count == baseline_pushes


# ════════════════════════════════════════════════════════════════════════════
#  4.6 — PROPERTY 10: bell-duration cascade by a uniform delta
# ════════════════════════════════════════════════════════════════════════════
def _bell_rows(db, weekday: int):
    return db.scalars(
        select(ActiveBellQueue).where(
            ActiveBellQueue.week_start_date == _real_monday(),
            ActiveBellQueue.weekday == weekday,
        ).order_by(ActiveBellQueue.sequence)
    ).all()


def _shift_minutes(t_old: time, t_new: time) -> int:
    base = date(2000, 1, 1)
    return round((datetime.combine(base, t_new) - datetime.combine(base, t_old)).total_seconds() / 60)


# Feature: agentic-assistant-upgrade, Property 10: Bell-duration changes cascade by a uniform delta
@settings(
    max_examples=100,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    slot_label=st.sampled_from(["Short Break", "Lunch Break"]),
    minutes=st.integers(min_value=5, max_value=45),
)
def test_bell_duration_change_cascades_uniformly(active_db, slot_label, minutes):
    """Property 10 (Validates 9.3).

    A valid bell-slot duration change sets the target slot's new duration and
    shifts every subsequent slot's start/end by the same signed delta
    (new_duration - old_duration).
    """
    _fresh(active_db)
    academic = _user(active_db, "academic")
    weekday = 0  # Monday — modify_bell_time resolves the week from today, weekday from the date

    before = _bell_rows(active_db, weekday)
    target = next(r for r in before if slot_label.lower() in r.label.lower())
    old_duration = _shift_minutes(target.actual_start, target.actual_end)
    delta = minutes - old_duration
    before_times = {r.sequence: (r.actual_start, r.actual_end) for r in before}

    monday_iso = _real_monday().isoformat()
    _, commit = _preview_then_confirm(
        active_db, academic, "school_event",
        {"event_type": "modify_bell", "class_name": slot_label, "minutes": minutes,
         "date": monday_iso, "reason": "cascade test"},
    )
    assert commit.get("success") is True, commit

    after = _bell_rows(active_db, weekday)
    after_target = next(r for r in after if r.sequence == target.sequence)

    # Target slot: start unchanged, new duration matches the request.
    assert after_target.actual_start == target.actual_start
    assert _shift_minutes(after_target.actual_start, after_target.actual_end) == minutes

    # Every subsequent slot shifted by exactly the signed delta.
    for r in after:
        if r.sequence <= target.sequence:
            continue
        old_start, old_end = before_times[r.sequence]
        assert _shift_minutes(old_start, r.actual_start) == delta
        assert _shift_minutes(old_end, r.actual_end) == delta


# ════════════════════════════════════════════════════════════════════════════
#  4.11 — PROPERTY 20: a write preview commits nothing and pushes nothing
# ════════════════════════════════════════════════════════════════════════════
def _write_call_specs():
    """Authorized write tool calls (as Academic Master) whose Phase-1 preview
    succeeds. ``needs_date_sim`` marks calls that resolve a named weekday."""
    return [
        {"tool": "modify_period",
         "args": {"action": "cancel", "class_name": "Form 1A", "period": 7, "day": "tue"}},
        {"tool": "modify_period",
         "args": {"action": "postpone", "class_name": "Form 1A", "period": 7, "minutes": 10, "day": "wed"}},
        {"tool": "school_event",
         "args": {"event_type": "modify_bell", "class_name": "Short Break", "minutes": 10}},
        {"tool": "notify_class",
         "args": {"class_name": "Form 1A", "message": "Bring your books"}},
        {"tool": "ring_bell", "args": {"pattern": "DOUBLE"}},
        {"tool": "assign_teacher",
         "args": {"teacher_name": "Mussa", "subject": "Mathematics", "class_name": "Form 1A"}},
    ]


_WRITE_SPECS = _write_call_specs()


# Feature: agentic-assistant-upgrade, Property 20: A write preview commits nothing and pushes nothing
@settings(
    max_examples=100,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(spec_idx=st.integers(min_value=0, max_value=len(_WRITE_SPECS) - 1))
def test_write_preview_commits_nothing_and_pushes_nothing(active_db, notifier_spy, spec_idx):
    """Property 20 (Validates 6.7, 6.10, 11.6).

    An authorized write's Phase-1 preview returns needs_confirmation + pending_id,
    leaves ActiveWeekTimetable / ActiveBellQueue / ScheduleOverride unchanged, and
    schedules no push.
    """
    _fresh(active_db)
    spec = _WRITE_SPECS[spec_idx]
    academic = _user(active_db, "academic")
    baseline_pushes = notifier_spy.count

    with _simulate_today(_real_monday()):
        result = execute_tool(active_db, academic, spec["tool"], dict(spec["args"]), conversation_id=CONV)

    # Phase-1 preview shape.
    assert result.get("status") == "needs_confirmation", result
    assert result.get("pending_id"), result

    # Nothing committed.
    assert active_db.scalar(
        select(ActiveWeekTimetable).where(
            ActiveWeekTimetable.week_start_date == _real_monday(),
            ActiveWeekTimetable.status != PeriodStatus.NORMAL,
        )
    ) is None
    changed_bell = active_db.scalar(
        select(ActiveBellQueue).where(
            ActiveBellQueue.week_start_date == _real_monday(),
            ActiveBellQueue.actual_start != ActiveBellQueue.original_start,
        )
    )
    assert changed_bell is None
    assert active_db.scalar(select(ScheduleOverride).where(ScheduleOverride.id != None)) is None

    # Nothing pushed during preview.
    assert notifier_spy.count == baseline_pushes


# ════════════════════════════════════════════════════════════════════════════
#  4.12 — PROPERTY 21: confirming expired/applied/unknown pending action is safe
# ════════════════════════════════════════════════════════════════════════════
# Feature: agentic-assistant-upgrade, Property 21: Confirming an expired, applied, or unknown pending action is safe
@settings(
    max_examples=100,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(case=st.sampled_from(["unknown", "applied", "expired"]))
def test_confirming_stale_pending_action_is_safe(active_db, notifier_spy, case):
    """Property 21 (Validates 6.11, 6.13).

    confirm_action with an unknown, already-applied, or expired pending_id returns
    a safe ``no_pending_action`` error, commits nothing, and schedules no push for
    the failed confirm.
    """
    _fresh(active_db)
    academic = _user(active_db, "academic")

    if case == "unknown":
        baseline = notifier_spy.count
        result = execute_tool(
            active_db, academic, "confirm_action",
            {"pending_id": "does-not-exist"}, conversation_id=CONV,
        )
        assert result.get("error") == "no_pending_action", result
        assert notifier_spy.count == baseline  # no push on the failed confirm

    elif case == "applied":
        # Preview → confirm once (this commit DOES push), then confirm again.
        with _simulate_today(_real_monday()):
            preview = execute_tool(
                active_db, academic, "modify_period",
                {"action": "cancel", "class_name": "Form 1A", "period": 7, "day": "tue"},
                conversation_id=CONV,
            )
            pid = preview["pending_id"]
            first = execute_tool(active_db, academic, "confirm_action",
                                 {"pending_id": pid}, conversation_id=CONV)
            assert first.get("success") is True, first

            # The second (already-applied) confirm must be a safe no-op.
            before_second = notifier_spy.count
            cancelled_rows = active_db.scalars(
                select(ActiveWeekTimetable).where(
                    ActiveWeekTimetable.week_start_date == _real_monday(),
                    ActiveWeekTimetable.status == PeriodStatus.CANCELLED,
                )
            ).all()
            count_before = len(cancelled_rows)

            second = execute_tool(active_db, academic, "confirm_action",
                                  {"pending_id": pid}, conversation_id=CONV)

        assert second.get("error") == "no_pending_action", second
        assert notifier_spy.count == before_second  # failed confirm pushes nothing
        cancelled_after = active_db.scalars(
            select(ActiveWeekTimetable).where(
                ActiveWeekTimetable.week_start_date == _real_monday(),
                ActiveWeekTimetable.status == PeriodStatus.CANCELLED,
            )
        ).all()
        assert len(cancelled_after) == count_before  # nothing changed

    else:  # expired
        baseline = notifier_spy.count
        # Store-level expiry with an injected far-future clock returns None.
        pid_store = pending_actions.create(
            CONV, "modify_period",
            {"action": "cancel", "class_name": "Form 1A", "period": 7}, "summary",
        )
        far_future = datetime.now() + timedelta(days=3650)
        assert pending_actions.consume(CONV, pid_store, now=far_future) is None

        # Executor-level: an already-expired pending id (negative TTL) confirms safely.
        pid_exec = pending_actions.create(
            CONV, "modify_period",
            {"action": "cancel", "class_name": "Form 1A", "period": 7}, "summary",
            ttl_seconds=-1,
        )
        result = execute_tool(active_db, academic, "confirm_action",
                              {"pending_id": pid_exec}, conversation_id=CONV)
        assert result.get("error") == "no_pending_action", result
        assert notifier_spy.count == baseline  # no push


# ════════════════════════════════════════════════════════════════════════════
#  4.7 — ACTION-TOOL EXAMPLE TESTS (R6.1–R6.6, R6.9, R7.4)
# ════════════════════════════════════════════════════════════════════════════
def test_modify_period_cancel_example_commits(active_db, notifier_spy):
    """R6.1: modify_period preview→confirm cancels the period in the active week."""
    _fresh(active_db)
    academic = _user(active_db, "academic")
    form = _class(active_db, "Form 1A")
    with _simulate_today(_real_monday()):
        _, commit = _preview_then_confirm(
            active_db, academic, "modify_period",
            {"action": "cancel", "class_name": "Form 1A", "period": 7, "day": "tue"},
        )
    assert commit.get("success") is True
    assert _active_row(active_db, form.id, 1, 7).status == PeriodStatus.CANCELLED


def test_notify_class_announcement_persists_class_announcement_override(active_db):
    """R6.2/R6.9: an announcement persists a CLASS_ANNOUNCEMENT override on commit."""
    _fresh(active_db)
    academic = _user(active_db, "academic")
    form = _class(active_db, "Form 1A")
    _, commit = _preview_then_confirm(
        active_db, academic, "notify_class",
        {"class_name": "Form 1A", "message": "Assembly moved to the hall", "type": "announcement"},
    )
    assert commit.get("success") is True
    override = active_db.scalar(
        select(ScheduleOverride).where(
            ScheduleOverride.event_type == EventType.CLASS_ANNOUNCEMENT,
            ScheduleOverride.class_id == form.id,
        )
    )
    assert override is not None
    assert override.message == "Assembly moved to the hall"


def test_ring_bell_example_commits(active_db, notifier_spy):
    """R6.3: ring_bell preview→confirm logs a manual ring (and pushes the pattern)."""
    _fresh(active_db)
    academic = _user(active_db, "academic")
    _, commit = _preview_then_confirm(
        active_db, academic, "ring_bell", {"pattern": "DOUBLE"},
    )
    assert commit.get("success") is True
    assert len(notifier_spy.calls_for("push_bell_ring")) == 1
    log = active_db.scalar(
        select(CommandLog).where(CommandLog.interpreted_tool == EventType.MANUAL_RING.value)
    )
    assert log is not None


def test_manage_request_substitute_example_commits(active_db):
    """R6.4: manage_request 'request' preview→confirm creates a pending override."""
    _fresh(active_db)
    academic = _user(active_db, "academic")
    form = _class(active_db, "Form 1A")
    with _simulate_today(_real_monday()), _simulate_now(datetime.combine(_real_monday(), time(7, 0))):
        _, commit = _preview_then_confirm(
            active_db, academic, "manage_request",
            {"action": "request", "class_name": "Form 1A", "period": 7, "reason": "sick"},
        )
    assert commit.get("success") is True
    override = active_db.scalar(
        select(ScheduleOverride).where(
            ScheduleOverride.event_type == EventType.REQUEST_SUBSTITUTE,
            ScheduleOverride.class_id == form.id,
        )
    )
    assert override is not None


def test_assign_teacher_example_commits(active_db):
    """R6.5: assign_teacher preview→confirm assigns a teacher to a subject/class."""
    _fresh(active_db)
    academic = _user(active_db, "academic")
    _, commit = _preview_then_confirm(
        active_db, academic, "assign_teacher",
        {"teacher_name": "Mussa", "subject": "Physics", "class_name": "Form 4C"},
    )
    assert commit.get("success") is True


def test_school_event_modify_bell_example_commits(active_db, notifier_spy):
    """R6.6: school_event modify_bell preview→confirm shortens a bell slot."""
    _fresh(active_db)
    academic = _user(active_db, "academic")
    _, commit = _preview_then_confirm(
        active_db, academic, "school_event",
        {"event_type": "modify_bell", "class_name": "Short Break", "minutes": 10,
         "date": _real_monday().isoformat()},
    )
    assert commit.get("success") is True
    assert len(notifier_spy.calls_for("push_all_update")) == 1


def test_rejected_write_writes_rejected_command_log(active_db):
    """R7.4: a rejected write records a REJECTED entry in the command log.

    The two-phase flow rejects unauthorized/invalid writes; the underlying write
    function (commit path) records the rejection in the command log. We drive the
    commit handler with a non-existent class so validation rejects deterministically.
    """
    _fresh(active_db)
    mussa = _user(active_db, "mussa")  # Teacher
    before = active_db.scalar(
        select(CommandLog).where(CommandLog.result == CommandResult.REJECTED)
    )
    assert before is None

    with _simulate_today(_real_monday()):
        result = agent._h_modify_period_commit(
            active_db, mussa,
            {"action": "cancel", "class_name": "Form 9Z", "period": 7, "day": "tue"},
        )

    assert result.get("success") is False
    rejected = active_db.scalar(
        select(CommandLog).where(CommandLog.result == CommandResult.REJECTED)
    )
    assert rejected is not None
    assert rejected.interpreted_tool == EventType.CANCEL.value
