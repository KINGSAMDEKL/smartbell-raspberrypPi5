"""
Enumerations that define the domain vocabulary of the SmartBell system.

Keeping these in one place makes the RBAC matrix, the event taxonomy and the
agent's tool schema all speak the same language.
"""
from __future__ import annotations

import enum


class Role(str, enum.Enum):
    """The five actors in a Tanzanian O-level school (separation of duties)."""
    SYSTEM_ADMIN = "SYSTEM_ADMIN"        # ICT — runs the machine
    HEAD_MASTER = "HEAD_MASTER"          # Mkuu wa Shule — top authority
    ACADEMIC_MASTER = "ACADEMIC_MASTER"  # Mwalimu wa Taaluma — owns timetable
    CLASS_TEACHER = "CLASS_TEACHER"      # HoD / class teacher — middle tier
    TEACHER = "TEACHER"                  # subject teacher — own periods only

    @property
    def rank(self) -> int:
        """Higher rank => more authority. Used for quick comparisons."""
        return {
            Role.TEACHER: 1,
            Role.CLASS_TEACHER: 2,
            Role.ACADEMIC_MASTER: 3,
            Role.HEAD_MASTER: 4,
            Role.SYSTEM_ADMIN: 5,
        }[self]


class PeriodKind(str, enum.Enum):
    """What a slot in the daily bell skeleton represents."""
    ASSEMBLY = "ASSEMBLY"
    LESSON = "LESSON"
    SHORT_BREAK = "SHORT_BREAK"
    LUNCH = "LUNCH"
    END_OF_DAY = "END_OF_DAY"


class EventType(str, enum.Enum):
    """The full event taxonomy (period / academic / school-wide / bell)."""
    # ── Period-level (teacher scope) ───────────────────────────
    POSTPONE = "POSTPONE"
    SHORTEN = "SHORTEN"
    EXTEND = "EXTEND"
    CANCEL = "CANCEL"
    SWAP = "SWAP"
    RELOCATE = "RELOCATE"
    SELF_STUDY = "SELF_STUDY"
    RUNNING_LATE = "RUNNING_LATE"
    REQUEST_SUBSTITUTE = "REQUEST_SUBSTITUTE"
    CLASS_ANNOUNCEMENT = "CLASS_ANNOUNCEMENT"

    # ── Academic-level (academic master scope) ─────────────────
    ASSIGN_SUBSTITUTE = "ASSIGN_SUBSTITUTE"
    APPROVE_REQUEST = "APPROVE_REQUEST"
    DENY_REQUEST = "DENY_REQUEST"
    RESHUFFLE = "RESHUFFLE"
    ADD_MAKEUP = "ADD_MAKEUP"
    MERGE_CLASS = "MERGE_CLASS"
    SPLIT_CLASS = "SPLIT_CLASS"
    EXAM_SCHEDULE = "EXAM_SCHEDULE"
    SPECIAL_DAY = "SPECIAL_DAY"

    # ── School-wide (head master scope, may touch bell) ────────
    EMERGENCY = "EMERGENCY"
    EARLY_CLOSURE = "EARLY_CLOSURE"
    LATE_START = "LATE_START"
    ASSEMBLY_INSERT = "ASSEMBLY_INSERT"
    DECLARE_HOLIDAY = "DECLARE_HOLIDAY"
    BROADCAST = "BROADCAST"
    REVOKE_OVERRIDE = "REVOKE_OVERRIDE"

    # ── Bell / hardware (system + manual) ──────────────────────
    SCHEDULED_RING = "SCHEDULED_RING"
    MANUAL_RING = "MANUAL_RING"
    EMERGENCY_BELL = "EMERGENCY_BELL"
    MUTE = "MUTE"


class OverrideStatus(str, enum.Enum):
    PENDING = "PENDING"        # awaiting approval (sensitive events)
    APPLIED = "APPLIED"        # active, affecting the live timetable
    REJECTED = "REJECTED"      # validation or approver rejected
    CANCELLED = "CANCELLED"    # revoked after being applied
    EXPIRED = "EXPIRED"        # its date has passed


class CommandResult(str, enum.Enum):
    SUCCESS = "SUCCESS"
    REJECTED = "REJECTED"
    PENDING_APPROVAL = "PENDING_APPROVAL"
    ERROR = "ERROR"


class DeviceType(str, enum.Enum):
    BELL = "BELL"
    DISPLAY = "DISPLAY"


class DeviceStatus(str, enum.Enum):
    ONLINE = "ONLINE"
    OFFLINE = "OFFLINE"
    UNKNOWN = "UNKNOWN"


class PeriodStatus(str, enum.Enum):
    """Status of a period in the active weekly timetable."""
    NORMAL = "NORMAL"
    POSTPONED = "POSTPONED"
    CANCELLED = "CANCELLED"
    SWAPPED = "SWAPPED"
    EXTENDED = "EXTENDED"
    SHORTENED = "SHORTENED"
    SELF_STUDY = "SELF_STUDY"
    SUBSTITUTE = "SUBSTITUTE"


class BellPattern(str, enum.Enum):
    """Distinct audible patterns the speaker/relay bell can produce."""
    SINGLE = "SINGLE"          # period start/end
    DOUBLE = "DOUBLE"          # break
    LONG = "LONG"              # lunch
    MELODY = "MELODY"          # assembly
    CONTINUOUS = "CONTINUOUS"  # emergency


# Events that are "sensitive" and therefore require approval before applying.
SENSITIVE_EVENTS: set[EventType] = {
    EventType.EMERGENCY,
    EventType.EARLY_CLOSURE,
    EventType.LATE_START,
    EventType.DECLARE_HOLIDAY,
    EventType.EXAM_SCHEDULE,
    EventType.MERGE_CLASS,
    EventType.SPLIT_CLASS,
    EventType.ASSEMBLY_INSERT,
}

# Events that may legitimately move the PUBLIC bell (head-master scope only).
BELL_AFFECTING_EVENTS: set[EventType] = {
    EventType.EMERGENCY,
    EventType.EARLY_CLOSURE,
    EventType.LATE_START,
    EventType.ASSEMBLY_INSERT,
    EventType.DECLARE_HOLIDAY,
    EventType.EMERGENCY_BELL,
    EventType.MANUAL_RING,
    EventType.MUTE,
}
