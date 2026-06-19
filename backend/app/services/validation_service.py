"""
Validation Service — the safety layer between the LLM and the database.

Three-stage validation:
  1. ASSIGNMENT CHECK — is this user assigned to this class/subject?
  2. EXISTENCE CHECK — does the period exist today in the base timetable?
  3. SCHEDULING RULES — timing constraints (not past, no overlap, within bounds)

Every tool call passes through validate() before writing any override.
Returns (ok: bool, reason: str) — the agent reads 'reason' to explain failures
to the user in friendly language.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from app.models.db_models import (
    BellSlot,
    ScheduleOverride,
    SchoolClass,
    Subject,
    TeachingAssignment,
    TimetableEntry,
    User,
)
from app.models.enums import EventType, OverrideStatus, PeriodKind, Role

# Maximum postpone/extend allowed (minutes)
MAX_SHIFT_MINUTES = 30
# Grace period: how many minutes after a period starts can it still be modified
GRACE_MINUTES = 5


@dataclass
class ValidationResult:
    ok: bool
    reason: str = ""
    # Resolved entities (populated on success for the caller to use)
    timetable_entry: TimetableEntry | None = None
    bell_slot: BellSlot | None = None
    school_class: SchoolClass | None = None


def validate_teacher_action(
    db: Session,
    user: User,
    event_type: EventType,
    class_name: str | None = None,
    subject_code: str | None = None,
    period_number: int | None = None,
    target_date: date | None = None,
    delta_minutes: int | None = None,
) -> ValidationResult:
    """
    Full 3-stage validation for a teacher-scoped action.
    """
    today = target_date or date.today()
    weekday = today.weekday()  # 0=Mon..4=Fri

    # ── Stage 0: Weekend check ──────────────────────────────────
    if weekday > 4:
        return ValidationResult(
            ok=False,
            reason=f"Today is {'Saturday' if weekday == 5 else 'Sunday'} — there are no scheduled periods on weekends.",
        )

    # ── Stage 1: Resolve class ──────────────────────────────────
    if class_name is None:
        return ValidationResult(ok=False, reason="No class specified.")

    # Normalize: "Form 2C", "form2c", "2C" → look up
    clean = class_name.strip().upper().replace(" ", "")
    school_class = db.scalar(
        select(SchoolClass).where(
            SchoolClass.name.ilike(f"%{class_name.strip()}%")
        )
    )
    if school_class is None:
        # Try pattern like "2C" → "Form 2C"
        school_class = db.scalar(
            select(SchoolClass).where(SchoolClass.name.ilike(f"%{clean}%"))
        )
    if school_class is None:
        return ValidationResult(
            ok=False,
            reason=f"I couldn't find a class matching '{class_name}'. Valid classes are Form 1A through Form 4C.",
        )

    # ── Stage 1b: Resolve subject (if provided) ─────────────────
    subject = None
    if subject_code:
        subject = db.scalar(
            select(Subject).where(
                (Subject.code.ilike(subject_code)) | (Subject.name.ilike(f"%{subject_code}%"))
            )
        )
        if subject is None:
            return ValidationResult(
                ok=False,
                reason=f"I don't recognize the subject '{subject_code}'.",
            )

    # ── Stage 1c: RBAC — assignment check (teachers only) ───────
    if user.role == Role.TEACHER:
        assignment_filter = and_(
            TeachingAssignment.teacher_id == user.id,
            TeachingAssignment.class_id == school_class.id,
        )
        if subject:
            assignment_filter = and_(
                assignment_filter,
                TeachingAssignment.subject_id == subject.id,
            )
        assignment = db.scalar(select(TeachingAssignment).where(assignment_filter))
        if assignment is None:
            # Find what they DO teach
            their_classes = db.scalars(
                select(TeachingAssignment).where(
                    TeachingAssignment.teacher_id == user.id
                )
            ).all()
            class_names = sorted(set(
                db.get(SchoolClass, a.class_id).name for a in their_classes
            ))
            return ValidationResult(
                ok=False,
                reason=(
                    f"Our records show you are not assigned to teach "
                    f"{'this subject in ' if subject else ''}{school_class.name}. "
                    f"Your classes are: {', '.join(class_names[:6])}."
                ),
            )

    # ── Stage 2: Find the timetable entry (existence) ───────────
    entry_filter = and_(
        TimetableEntry.class_id == school_class.id,
        TimetableEntry.weekday == weekday,
        TimetableEntry.is_active == True,
    )
    if period_number is not None:
        entry_filter = and_(entry_filter, TimetableEntry.period_number == period_number)
    if subject:
        entry_filter = and_(entry_filter, TimetableEntry.subject_id == subject.id)
    if user.role == Role.TEACHER:
        entry_filter = and_(entry_filter, TimetableEntry.teacher_id == user.id)

    entry = db.scalar(select(TimetableEntry).where(entry_filter))
    if entry is None:
        day_names = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]
        return ValidationResult(
            ok=False,
            reason=(
                f"There is no matching period for {school_class.name}"
                f"{' (' + subject.name + ')' if subject else ''}"
                f" on {day_names[weekday]}"
                f"{' (Period ' + str(period_number) + ')' if period_number else ''}. "
                f"Would you like me to show your full schedule for today?"
            ),
        )

    # ── Stage 2b: Get the bell slot for timing ──────────────────
    bell_slot = db.scalar(
        select(BellSlot).where(
            BellSlot.period_number == entry.period_number,
            BellSlot.kind == PeriodKind.LESSON,
        )
    )
    if bell_slot is None:
        return ValidationResult(ok=False, reason="Internal error: bell slot not found.")

    # ── Stage 3: Scheduling rules ───────────────────────────────
    now = datetime.now()
    slot_start = datetime.combine(today, bell_slot.start_time)
    slot_end = datetime.combine(today, bell_slot.end_time)

    # Check if period already finished (with grace)
    if today == date.today() and now > slot_end + timedelta(minutes=GRACE_MINUTES):
        return ValidationResult(
            ok=False,
            reason=(
                f"Period {entry.period_number} ({bell_slot.start_time.strftime('%H:%M')}–"
                f"{bell_slot.end_time.strftime('%H:%M')}) has already ended. "
                f"I can only modify current or future periods."
            ),
        )

    # Check delta bounds for POSTPONE/EXTEND/SHORTEN
    if delta_minutes is not None and event_type in (
        EventType.POSTPONE, EventType.EXTEND, EventType.SHORTEN
    ):
        if abs(delta_minutes) > MAX_SHIFT_MINUTES:
            return ValidationResult(
                ok=False,
                reason=f"The maximum allowed shift is {MAX_SHIFT_MINUTES} minutes. You requested {abs(delta_minutes)} minutes.",
            )

        # Check overlap with next period
        if event_type == EventType.POSTPONE and delta_minutes > 0:
            next_slot = db.scalar(
                select(BellSlot).where(
                    BellSlot.period_number == entry.period_number + 1,
                    BellSlot.kind == PeriodKind.LESSON,
                )
            )
            if next_slot:
                new_end = slot_end + timedelta(minutes=delta_minutes)
                next_start = datetime.combine(today, next_slot.start_time)
                if new_end > next_start:
                    return ValidationResult(
                        ok=False,
                        reason=(
                            f"Postponing by {delta_minutes} minutes would push your period past "
                            f"{next_slot.start_time.strftime('%H:%M')} and overlap with the next period. "
                            f"Maximum safe postpone is {int((next_start - slot_end).total_seconds() // 60)} minutes."
                        ),
                    )

    # Check if there's already an active override for this exact slot
    existing = db.scalar(
        select(ScheduleOverride).where(
            ScheduleOverride.class_id == school_class.id,
            ScheduleOverride.period_number == entry.period_number,
            ScheduleOverride.target_date == today,
            ScheduleOverride.status == OverrideStatus.APPLIED,
        )
    )
    if existing and event_type not in (EventType.CANCEL, EventType.REVOKE_OVERRIDE):
        return ValidationResult(
            ok=False,
            reason=(
                f"There is already an active change for {school_class.name} Period {entry.period_number} today "
                f"(a {existing.event_type.value} was applied earlier). "
                f"Would you like me to cancel it first, or apply a different action?"
            ),
        )

    # ── All clear ───────────────────────────────────────────────
    return ValidationResult(
        ok=True,
        timetable_entry=entry,
        bell_slot=bell_slot,
        school_class=school_class,
    )
