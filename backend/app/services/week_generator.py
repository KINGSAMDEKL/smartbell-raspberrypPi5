"""
Week Generator Service — generates active weekly timetables and bell queues
from the base templates.

Called:
  - On server startup (ensures current week exists)
  - Every Sunday night (automated via scheduler)
  - On-demand by admin ("regenerate week")

The active_week_timetable and active_bell_queue are the LIVE truth that:
  - The LLM reads for all queries
  - The class displays show
  - The bell scheduler uses for ring times
  - Actions (postpone/cancel/swap) modify directly
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.models.db_models import (
    ActiveBellQueue,
    ActiveWeekTimetable,
    BellSlot,
    NextWeekBellQueue,
    NextWeekTimetable,
    SchoolClass,
    Subject,
    TimetableEntry,
    User,
)
from app.models.enums import PeriodKind, PeriodStatus, BellPattern


def get_week_start(target_date: date | None = None) -> date:
    """Get Monday of the week containing target_date."""
    d = target_date or date.today()
    return d - timedelta(days=d.weekday())


def generate_active_week(db: Session, force: bool = False) -> dict:
    """
    Generate the active_week_timetable and active_bell_queue for the current week.
    If already exists and force=False, skip.
    Returns stats about what was generated.
    """
    week_start = get_week_start()
    
    # Check if already generated
    existing = db.scalar(
        select(ActiveWeekTimetable).where(ActiveWeekTimetable.week_start_date == week_start).limit(1)
    )
    if existing and not force:
        return {"status": "exists", "week_start": week_start.isoformat(), "message": "Active week already generated."}

    # Clear existing data for this week
    db.execute(delete(ActiveWeekTimetable).where(ActiveWeekTimetable.week_start_date == week_start))
    db.execute(delete(ActiveBellQueue).where(ActiveBellQueue.week_start_date == week_start))

    # Get all bell slots (base schedule)
    bell_slots = db.scalars(select(BellSlot).order_by(BellSlot.sequence)).all()
    bell_map = {s.period_number: s for s in bell_slots if s.period_number is not None}

    # Get all active timetable entries
    entries = db.scalars(
        select(TimetableEntry).where(TimetableEntry.is_active == True)
    ).all()

    # Generate timetable entries for each weekday
    tt_count = 0
    for e in entries:
        bell_slot = bell_map.get(e.period_number)
        if not bell_slot:
            continue

        row = ActiveWeekTimetable(
            week_start_date=week_start,
            class_id=e.class_id,
            weekday=e.weekday,
            period_number=e.period_number,
            subject_id=e.subject_id,
            teacher_id=e.teacher_id,
            room_id=e.room_id,
            status=PeriodStatus.NORMAL,
            original_start_time=bell_slot.start_time,
            original_end_time=bell_slot.end_time,
            actual_start_time=bell_slot.start_time,
            actual_end_time=bell_slot.end_time,
            reason=None,
            modified_by=None,
            modified_at=None,
        )
        db.add(row)
        tt_count += 1

    # Generate bell queue for each weekday (Mon-Fri)
    bell_count = 0
    for weekday in range(5):
        for slot in bell_slots:
            row = ActiveBellQueue(
                week_start_date=week_start,
                weekday=weekday,
                sequence=slot.sequence,
                label=slot.label,
                kind=slot.kind,
                period_number=slot.period_number,
                original_start=slot.start_time,
                original_end=slot.end_time,
                actual_start=slot.start_time,
                actual_end=slot.end_time,
                ring_pattern=slot.ring_pattern,
                is_active=slot.rings,
                reason=None,
                modified_by=None,
                modified_at=None,
            )
            db.add(row)
            bell_count += 1

    db.commit()
    return {
        "status": "generated",
        "week_start": week_start.isoformat(),
        "timetable_entries": tt_count,
        "bell_queue_entries": bell_count,
    }


def generate_next_week(db: Session, force: bool = False) -> dict:
    """Generate next_week_timetable and next_week_bell_queue."""
    next_week_start = get_week_start() + timedelta(weeks=1)

    existing = db.scalar(
        select(NextWeekTimetable).where(NextWeekTimetable.week_start_date == next_week_start).limit(1)
    )
    if existing and not force:
        return {"status": "exists", "week_start": next_week_start.isoformat()}

    db.execute(delete(NextWeekTimetable).where(NextWeekTimetable.week_start_date == next_week_start))
    db.execute(delete(NextWeekBellQueue).where(NextWeekBellQueue.week_start_date == next_week_start))

    bell_slots = db.scalars(select(BellSlot).order_by(BellSlot.sequence)).all()
    bell_map = {s.period_number: s for s in bell_slots if s.period_number is not None}

    entries = db.scalars(select(TimetableEntry).where(TimetableEntry.is_active == True)).all()

    tt_count = 0
    for e in entries:
        bell_slot = bell_map.get(e.period_number)
        if not bell_slot:
            continue
        db.add(NextWeekTimetable(
            week_start_date=next_week_start, class_id=e.class_id, weekday=e.weekday,
            period_number=e.period_number, subject_id=e.subject_id, teacher_id=e.teacher_id,
            room_id=e.room_id, status=PeriodStatus.NORMAL,
            original_start_time=bell_slot.start_time, original_end_time=bell_slot.end_time,
            actual_start_time=bell_slot.start_time, actual_end_time=bell_slot.end_time,
        ))
        tt_count += 1

    bell_count = 0
    for weekday in range(5):
        for slot in bell_slots:
            db.add(NextWeekBellQueue(
                week_start_date=next_week_start, weekday=weekday, sequence=slot.sequence,
                label=slot.label, kind=slot.kind, period_number=slot.period_number,
                original_start=slot.start_time, original_end=slot.end_time,
                actual_start=slot.start_time, actual_end=slot.end_time,
                ring_pattern=slot.ring_pattern, is_active=slot.rings,
            ))
            bell_count += 1

    db.commit()
    return {"status": "generated", "week_start": next_week_start.isoformat(),
            "timetable_entries": tt_count, "bell_queue_entries": bell_count}


def rotate_weeks(db: Session) -> dict:
    """
    Called Sunday night: next_week becomes active_week, new next_week generated.
    """
    # Delete old active week
    db.execute(delete(ActiveWeekTimetable))
    db.execute(delete(ActiveBellQueue))
    db.commit()

    # Generate fresh active week (from base)
    result1 = generate_active_week(db, force=True)
    result2 = generate_next_week(db, force=True)

    return {"active_week": result1, "next_week": result2}


def ensure_weeks_exist(db: Session) -> None:
    """Called on startup — ensures both weeks exist."""
    generate_active_week(db, force=False)
    generate_next_week(db, force=False)
