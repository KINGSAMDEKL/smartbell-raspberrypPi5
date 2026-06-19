"""
SmartBell domain model (SQLAlchemy ORM).

Design principles
-----------------
* BASE TIMETABLE is the immutable "truth" for a normal day.
* SCHEDULE OVERRIDES are date-scoped layers applied on top — they record
  WHO changed WHAT, WHEN, and WHY, and they are never deleted (audit/history).
* The PUBLIC BELL is driven by a deterministic skeleton (BellSlot), totally
  independent of the LLM.
* Everything an actor does flows through CommandLog for full traceability.
"""
from __future__ import annotations

import uuid
from datetime import date, datetime, time

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Enum as SAEnum,
    ForeignKey,
    Integer,
    String,
    Text,
    Time,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.models.enums import (
    BellPattern,
    CommandResult,
    DeviceStatus,
    DeviceType,
    EventType,
    OverrideStatus,
    PeriodKind,
    Role,
)


def _uuid() -> str:
    return str(uuid.uuid4())


# ════════════════════════════════════════════════════════════════
#  PEOPLE
# ════════════════════════════════════════════════════════════════
class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(60), unique=True, index=True)
    email: Mapped[str] = mapped_column(String(160), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))

    title: Mapped[str] = mapped_column(String(16), default="")       # Mr, Mrs, Dr, Prof, Ms
    full_name: Mapped[str] = mapped_column(String(120))
    role: Mapped[Role] = mapped_column(SAEnum(Role), default=Role.TEACHER, index=True)

    avatar_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(40), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    last_login: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # relationships
    assignments: Mapped[list["TeachingAssignment"]] = relationship(
        back_populates="teacher", cascade="all, delete-orphan"
    )
    settings: Mapped["UserSettings"] = relationship(
        back_populates="user", uselist=False, cascade="all, delete-orphan"
    )

    @property
    def display_name(self) -> str:
        """e.g. 'Mr Mussa Ally' — what the agent calls the user."""
        return f"{self.title} {self.full_name}".strip()


class UserSettings(Base):
    __tablename__ = "user_settings"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    theme: Mapped[str] = mapped_column(String(20), default="dark")      # light|dark|system|oled
    font_size: Mapped[int] = mapped_column(Integer, default=15)
    sidebar_open: Mapped[bool] = mapped_column(Boolean, default=True)
    notifications: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    user: Mapped["User"] = relationship(back_populates="settings")


# ════════════════════════════════════════════════════════════════
#  SCHOOL STRUCTURE
# ════════════════════════════════════════════════════════════════
class SchoolClass(Base):
    """A class/stream, e.g. Form 2 stream C => 'Form 2C'."""
    __tablename__ = "classes"
    __table_args__ = (UniqueConstraint("form_level", "stream", name="uq_class_form_stream"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    form_level: Mapped[int] = mapped_column(Integer)        # 1..4
    stream: Mapped[str] = mapped_column(String(4))          # A, B, C
    name: Mapped[str] = mapped_column(String(32), index=True)  # "Form 2C"
    room_id: Mapped[int | None] = mapped_column(ForeignKey("rooms.id"), nullable=True)
    class_teacher_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)

    room: Mapped["Room"] = relationship()


class Room(Base):
    __tablename__ = "rooms"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(48), unique=True)   # "Room 12", "Physics Lab"
    is_lab: Mapped[bool] = mapped_column(Boolean, default=False)
    capacity: Mapped[int | None] = mapped_column(Integer, nullable=True)


class Subject(Base):
    __tablename__ = "subjects"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(60), unique=True)   # "Basic Mathematics"
    code: Mapped[str] = mapped_column(String(12), unique=True)   # "MATH"
    is_core: Mapped[bool] = mapped_column(Boolean, default=True)


class TeachingAssignment(Base):
    """Which teacher teaches which subject to which class (authority source)."""
    __tablename__ = "teaching_assignments"
    __table_args__ = (
        UniqueConstraint("teacher_id", "subject_id", "class_id", name="uq_assignment"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    teacher_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    subject_id: Mapped[int] = mapped_column(ForeignKey("subjects.id"))
    class_id: Mapped[int] = mapped_column(ForeignKey("classes.id"))

    teacher: Mapped["User"] = relationship(back_populates="assignments")
    subject: Mapped["Subject"] = relationship()
    school_class: Mapped["SchoolClass"] = relationship()


# ════════════════════════════════════════════════════════════════
#  BELL SKELETON  (deterministic, public, LLM-independent)
# ════════════════════════════════════════════════════════════════
class BellSlot(Base):
    """
    The fixed daily skeleton: assembly, periods 1..N, breaks, lunch, end.
    The scheduler rings the public bell at these boundaries. This NEVER
    changes per class — it is the school-wide clock.
    """
    __tablename__ = "bell_slots"

    id: Mapped[int] = mapped_column(primary_key=True)
    sequence: Mapped[int] = mapped_column(Integer, index=True)   # ordering across the day
    kind: Mapped[PeriodKind] = mapped_column(SAEnum(PeriodKind))
    label: Mapped[str] = mapped_column(String(40))              # "Period 1", "Short Break"
    period_number: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 1..9 for lessons
    start_time: Mapped[time] = mapped_column(Time)
    end_time: Mapped[time] = mapped_column(Time)
    ring_pattern: Mapped[BellPattern] = mapped_column(
        SAEnum(BellPattern), default=BellPattern.SINGLE
    )
    rings: Mapped[bool] = mapped_column(Boolean, default=True)   # some slots may be silent


# ════════════════════════════════════════════════════════════════
#  BASE TIMETABLE  (truth for a normal week)
# ════════════════════════════════════════════════════════════════
class TimetableEntry(Base):
    """
    One lesson in the weekly base timetable:
      (class, weekday, period_number) -> (subject, teacher, room)
    Version-stamped so admins can INSERT a whole new base timetable and
    keep history. Only one version is `is_active` at a time.
    """
    __tablename__ = "timetable_entries"
    __table_args__ = (
        UniqueConstraint(
            "version", "class_id", "weekday", "period_number",
            name="uq_timetable_slot",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(Integer, default=1, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)

    class_id: Mapped[int] = mapped_column(ForeignKey("classes.id"), index=True)
    weekday: Mapped[int] = mapped_column(Integer, index=True)   # 0=Mon .. 4=Fri
    period_number: Mapped[int] = mapped_column(Integer)         # matches BellSlot.period_number

    subject_id: Mapped[int] = mapped_column(ForeignKey("subjects.id"))
    teacher_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    room_id: Mapped[int | None] = mapped_column(ForeignKey("rooms.id"), nullable=True)

    school_class: Mapped["SchoolClass"] = relationship()
    subject: Mapped["Subject"] = relationship()
    teacher: Mapped["User"] = relationship()
    room: Mapped["Room"] = relationship()


class TimetableVersion(Base):
    """Metadata for each base-timetable version (for admin history & reset)."""
    __tablename__ = "timetable_versions"

    id: Mapped[int] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(Integer, unique=True, index=True)
    label: Mapped[str] = mapped_column(String(120))            # "Term 1 2026"
    is_active: Mapped[bool] = mapped_column(Boolean, default=False)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)


# ════════════════════════════════════════════════════════════════
#  OVERRIDES  (dynamic changes — the headline feature)
# ════════════════════════════════════════════════════════════════
class ScheduleOverride(Base):
    """
    A date-scoped dynamic change layered on top of the base timetable.
    Persisted permanently for reference/audit. The live timetable for a class
    on a given date = base entries + applied overrides for that date.
    """
    __tablename__ = "schedule_overrides"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    event_type: Mapped[EventType] = mapped_column(SAEnum(EventType), index=True)
    status: Mapped[OverrideStatus] = mapped_column(
        SAEnum(OverrideStatus), default=OverrideStatus.APPLIED, index=True
    )

    target_date: Mapped[date] = mapped_column(Date, index=True)

    # what is affected (nullable for school-wide events)
    class_id: Mapped[int | None] = mapped_column(ForeignKey("classes.id"), nullable=True, index=True)
    period_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    subject_id: Mapped[int | None] = mapped_column(ForeignKey("subjects.id"), nullable=True)

    # change payload (interpreted per event_type)
    delta_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    new_start_time: Mapped[time | None] = mapped_column(Time, nullable=True)
    new_end_time: Mapped[time | None] = mapped_column(Time, nullable=True)
    new_room_id: Mapped[int | None] = mapped_column(ForeignKey("rooms.id"), nullable=True)
    new_teacher_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    swap_with_period: Mapped[int | None] = mapped_column(Integer, nullable=True)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)   # announcement / reason

    # provenance / audit
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    approved_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    cancelled_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    creator: Mapped["User"] = relationship(foreign_keys=[created_by])
    school_class: Mapped["SchoolClass"] = relationship()


# ════════════════════════════════════════════════════════════════
#  AUDIT  (every natural-language command + outcome)
# ════════════════════════════════════════════════════════════════
class CommandLog(Base):
    __tablename__ = "command_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True, index=True)
    raw_text: Mapped[str] = mapped_column(Text)                 # what the user typed
    interpreted_tool: Mapped[str | None] = mapped_column(String(60), nullable=True)
    interpreted_args: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON
    result: Mapped[CommandResult] = mapped_column(SAEnum(CommandResult), index=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)  # why rejected / detail
    override_id: Mapped[str | None] = mapped_column(
        ForeignKey("schedule_overrides.id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), index=True)


# ════════════════════════════════════════════════════════════════
#  CHAT PERSISTENCE
# ════════════════════════════════════════════════════════════════
class Conversation(Base):
    __tablename__ = "conversations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    title: Mapped[str] = mapped_column(String(200), default="New chat")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    messages: Mapped[list["Message"]] = relationship(
        back_populates="conversation",
        cascade="all, delete-orphan",
        order_by="Message.created_at",
    )


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("conversations.id"), index=True
    )
    role: Mapped[str] = mapped_column(String(20))      # user | assistant | tool
    content: Mapped[str] = mapped_column(Text)
    tool_calls: Mapped[str | None] = mapped_column(Text, nullable=True)   # JSON
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    conversation: Mapped["Conversation"] = relationship(back_populates="messages")


# ════════════════════════════════════════════════════════════════
#  HARDWARE DEVICES  (bell + displays)
# ════════════════════════════════════════════════════════════════
class Device(Base):
    __tablename__ = "devices"

    id: Mapped[int] = mapped_column(primary_key=True)
    device_uid: Mapped[str] = mapped_column(String(80), unique=True, index=True)  # MAC / id
    name: Mapped[str] = mapped_column(String(80))
    device_type: Mapped[DeviceType] = mapped_column(SAEnum(DeviceType))
    # for DISPLAY devices: which class they show
    class_id: Mapped[int | None] = mapped_column(ForeignKey("classes.id"), nullable=True)
    status: Mapped[DeviceStatus] = mapped_column(SAEnum(DeviceStatus), default=DeviceStatus.UNKNOWN)
    last_seen: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(45), nullable=True)

    school_class: Mapped["SchoolClass"] = relationship()


# ════════════════════════════════════════════════════════════════
#  ACTIVE WEEKLY TIMETABLE (live, editable, what LLM/displays read)
# ════════════════════════════════════════════════════════════════

from app.models.enums import PeriodStatus


class ActiveWeekTimetable(Base):
    """
    The LIVE timetable for the current week. Generated from base + overrides.
    This is what the LLM reads, displays show, and actions modify directly.
    When a period is postponed/cancelled, this row is updated in-place.
    """
    __tablename__ = "active_week_timetable"

    id: Mapped[int] = mapped_column(primary_key=True)
    week_start_date: Mapped[date] = mapped_column(Date, index=True)  # Monday of this week
    class_id: Mapped[int] = mapped_column(ForeignKey("classes.id"), index=True)
    weekday: Mapped[int] = mapped_column(Integer, index=True)  # 0=Mon..4=Fri
    period_number: Mapped[int] = mapped_column(Integer)

    subject_id: Mapped[int] = mapped_column(ForeignKey("subjects.id"))
    teacher_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    room_id: Mapped[int | None] = mapped_column(ForeignKey("rooms.id"), nullable=True)

    # Status & timing
    status: Mapped[PeriodStatus] = mapped_column(SAEnum(PeriodStatus), default=PeriodStatus.NORMAL)
    original_start_time: Mapped[time] = mapped_column(Time)
    original_end_time: Mapped[time] = mapped_column(Time)
    actual_start_time: Mapped[time] = mapped_column(Time)  # May differ if postponed/shifted
    actual_end_time: Mapped[time] = mapped_column(Time)

    # Modification tracking
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    modified_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    modified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # Relationships
    school_class: Mapped["SchoolClass"] = relationship(foreign_keys=[class_id])
    subject: Mapped["Subject"] = relationship()
    teacher: Mapped["User"] = relationship(foreign_keys=[teacher_id])


class NextWeekTimetable(Base):
    """
    The timetable for NEXT week. Same structure as active_week.
    Used for advance planning. Becomes active_week on rotation.
    """
    __tablename__ = "next_week_timetable"

    id: Mapped[int] = mapped_column(primary_key=True)
    week_start_date: Mapped[date] = mapped_column(Date, index=True)
    class_id: Mapped[int] = mapped_column(ForeignKey("classes.id"), index=True)
    weekday: Mapped[int] = mapped_column(Integer, index=True)
    period_number: Mapped[int] = mapped_column(Integer)

    subject_id: Mapped[int] = mapped_column(ForeignKey("subjects.id"))
    teacher_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    room_id: Mapped[int | None] = mapped_column(ForeignKey("rooms.id"), nullable=True)

    status: Mapped[PeriodStatus] = mapped_column(SAEnum(PeriodStatus), default=PeriodStatus.NORMAL)
    original_start_time: Mapped[time] = mapped_column(Time)
    original_end_time: Mapped[time] = mapped_column(Time)
    actual_start_time: Mapped[time] = mapped_column(Time)
    actual_end_time: Mapped[time] = mapped_column(Time)

    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    modified_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    modified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    school_class: Mapped["SchoolClass"] = relationship(foreign_keys=[class_id])
    subject: Mapped["Subject"] = relationship()
    teacher: Mapped["User"] = relationship(foreign_keys=[teacher_id])


# ════════════════════════════════════════════════════════════════
#  ACTIVE BELL QUEUE (live bell timing, what scheduler reads)
# ════════════════════════════════════════════════════════════════

class ActiveBellQueue(Base):
    """
    The LIVE bell queue for the current week. Generated from base bell_slots.
    When break is shortened or school starts late, these rows are updated
    and all downstream times are recalculated.
    The bell scheduler daemon reads THIS, not base bell_slots.
    """
    __tablename__ = "active_bell_queue"

    id: Mapped[int] = mapped_column(primary_key=True)
    week_start_date: Mapped[date] = mapped_column(Date, index=True)
    weekday: Mapped[int] = mapped_column(Integer, index=True)  # 0=Mon..4=Fri
    sequence: Mapped[int] = mapped_column(Integer)
    label: Mapped[str] = mapped_column(String(60))
    kind: Mapped[PeriodKind] = mapped_column(SAEnum(PeriodKind))
    period_number: Mapped[int | None] = mapped_column(Integer, nullable=True)

    original_start: Mapped[time] = mapped_column(Time)
    original_end: Mapped[time] = mapped_column(Time)
    actual_start: Mapped[time] = mapped_column(Time)
    actual_end: Mapped[time] = mapped_column(Time)

    ring_pattern: Mapped[BellPattern] = mapped_column(SAEnum(BellPattern), default=BellPattern.SINGLE)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    modified_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    modified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class NextWeekBellQueue(Base):
    """Bell queue for next week. Same structure."""
    __tablename__ = "next_week_bell_queue"

    id: Mapped[int] = mapped_column(primary_key=True)
    week_start_date: Mapped[date] = mapped_column(Date, index=True)
    weekday: Mapped[int] = mapped_column(Integer, index=True)
    sequence: Mapped[int] = mapped_column(Integer)
    label: Mapped[str] = mapped_column(String(60))
    kind: Mapped[PeriodKind] = mapped_column(SAEnum(PeriodKind))
    period_number: Mapped[int | None] = mapped_column(Integer, nullable=True)

    original_start: Mapped[time] = mapped_column(Time)
    original_end: Mapped[time] = mapped_column(Time)
    actual_start: Mapped[time] = mapped_column(Time)
    actual_end: Mapped[time] = mapped_column(Time)

    ring_pattern: Mapped[BellPattern] = mapped_column(SAEnum(BellPattern), default=BellPattern.SINGLE)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    modified_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    modified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
