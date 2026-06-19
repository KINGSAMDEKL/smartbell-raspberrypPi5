"""SmartBell agent upgrade — extended tool catalogue (40+ tools).

This is an **additive** extension to ``app.services.agent``. It does NOT rewrite
the existing agent; it appends a richer set of granular query/action tools and
re-projects the model-facing ``TOOLS`` and executor-facing ``TOOL_SPECS`` so the
new tools become available with zero changes to the existing 17.

Drop this package into ``backend/app/services/`` of the SmartBell repo and call
``smartbell_agent_upgrade.install()`` once at startup (see AGENT_UPGRADE.md).

Why additive (not a rewrite):
  * ``agent.TOOL_DEFS`` is the single source of truth; ``agent.TOOLS`` /
    ``agent.TOOL_SPECS`` are *projected* from it and read at call time by
    ``_call_llm`` / ``execute_tool`` / ``run_agent``. So extending ``TOOL_DEFS``
    and re-projecting is enough — the executor's validation, two-phase
    preview/confirm, RBAC and audit all apply to the new tools automatically.
  * Every handler delegates to an EXISTING ``timetable_ops`` function, so the new
    tools perform real, governed reads/writes (never hardcoded data).

Design intent (per the 70B-online / 3B-offline hybrid):
  * More **granular** tools give the strong online model clearer intent and let
    it perform "anything imaginable" on the school's data.
  * Writes still go through the deterministic safety layer (RBAC + scheduling
    validation in ``validation_service``/``timetable_ops`` + two-phase confirm +
    audit). Capability grows; correctness guarantees do not change.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

# These imports resolve when the package lives inside the SmartBell backend.
from app.models.enums import Role
from app.services import timetable_ops as ops

# ════════════════════════════════════════════════════════════════
#  Shared vocabularies + helpers (kept consistent with agent.py)
# ════════════════════════════════════════════════════════════════
_DAY_ENUM = ["today", "mon", "tue", "wed", "thu", "fri"]
_WEEK_ENUM = ["this", "next"]

_DAY_MAP = {
    "mon": 0, "monday": 0,
    "tue": 1, "tues": 1, "tuesday": 1,
    "wed": 2, "weds": 2, "wednesday": 2,
    "thu": 3, "thur": 3, "thurs": 3, "thursday": 3,
    "fri": 4, "friday": 4,
}


def _weekday(day: str | None, *, default_today: bool = True) -> int | None:
    """Resolve a day token to a weekday index (Mon=0..Fri=4), or None.

    'today' (or empty) resolves to today's weekday on a weekday, else None on a
    weekend so callers can ask which day is meant.
    """
    d = (day or "").strip().lower()
    if not d or d == "today":
        if not default_today:
            return None
        wd = date.today().weekday()
        return wd if wd <= 4 else None
    return _DAY_MAP.get(d)


def _monday(next_week: bool = False) -> date:
    today = date.today()
    monday = today - timedelta(days=today.weekday())
    return monday + timedelta(days=7) if next_week else monday


def _anchored_date(day: str | None, next_week: bool = False) -> date | None:
    """Resolve a day token to a concrete date in this/next week, or None."""
    wd = _weekday(day)
    if wd is None:
        return None
    return _monday(next_week) + timedelta(days=wd)


def _int(v: Any) -> int | None:
    try:
        return int(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


# ════════════════════════════════════════════════════════════════
#  QUERY HANDLERS  (read-only; signature (db, user, args) -> dict)
# ════════════════════════════════════════════════════════════════

def _q_current_datetime(db, user, args) -> dict:
    """The system clock: now, day, date, week, school-day status, current period.

    This is the canonical 'what time/day/date is it now' tool, giving the model
    explicit access to the live clock and the active period.
    """
    now = datetime.now()
    wd = now.weekday()
    day_names = ["Monday", "Tuesday", "Wednesday", "Thursday",
                 "Friday", "Saturday", "Sunday"]
    out: dict[str, Any] = {
        "now": now.strftime("%Y-%m-%d %H:%M:%S"),
        "time": now.strftime("%H:%M"),
        "date": now.strftime("%Y-%m-%d"),
        "day": day_names[wd],
        "weekday_index": wd,
        "is_school_day": wd <= 4,
        "week_start": _monday().isoformat(),
        "next_week_start": _monday(True).isoformat(),
    }
    try:
        out["status"] = ops.get_today_status(db)
    except Exception:
        pass
    try:
        out["current_period"] = ops.get_current_period(db)
    except Exception:
        pass
    return out


def _q_teacher_timetable(db, user, args) -> dict:
    """A named teacher's periods for a day (profile + schedule)."""
    name = (args.get("teacher") or args.get("name") or "").strip()
    td = _anchored_date(args.get("day", "today"), (args.get("week") or "this") == "next")
    return ops.get_teacher_info(db, name, td)


def _q_teacher_workload(db, user, args) -> dict:
    """A teacher's total weekly workload (periods per subject/class)."""
    return ops.get_teacher_workload(db, (args.get("teacher") or args.get("name") or "").strip())


def _q_teacher_info(db, user, args) -> dict:
    """A teacher's full profile: subjects, classes, contact, workload."""
    return ops.get_teacher_info(db, (args.get("teacher") or args.get("name") or "").strip())


def _q_class_subjects(db, user, args) -> dict:
    """All subjects a class takes and who teaches each."""
    return ops.get_class_subjects(db, (args.get("class_name") or "").strip())


def _q_class_week_timetable(db, user, args) -> dict:
    """A class's full Monday–Friday weekly timetable."""
    return ops.get_weekly_timetable(db, (args.get("class_name") or "").strip())


def _q_class_now(db, user, args) -> dict:
    """What a specific class is doing right now."""
    return ops.get_class_current_period(db, (args.get("class_name") or "").strip())


def _q_period_at_time(db, user, args) -> dict:
    """What is scheduled at a specific clock time (HH:MM), optionally for a class."""
    cls = (args.get("class_name") or "").strip() or None
    return ops.get_period_at_time(db, (args.get("time") or "").strip(), class_name=cls)


def _q_available_teachers(db, user, args) -> dict:
    """Which teachers are free at a given period/day."""
    wd = _weekday(args.get("day", "today")) or 0
    return ops.get_available_teachers(db, _int(args.get("period")) or 1, wd)


def _q_room_availability(db, user, args) -> dict:
    """Whether a room/class is free at a given period/day."""
    wd = _weekday(args.get("day", "today")) or 0
    return ops.get_room_availability(db, (args.get("room") or "").strip(),
                                     _int(args.get("period")) or 1, wd)


def _q_unassigned_slots(db, user, args) -> dict:
    """Timetable slots that have no teacher assigned (gaps to fill)."""
    return ops.get_unassigned_slots(db, _weekday(args.get("day")) if args.get("day") else None)


def _q_pending_requests(db, user, args) -> dict:
    """All open substitute/cover requests awaiting approval."""
    return ops.get_pending_requests(db)


def _q_search_timetable(db, user, args) -> dict:
    """Free-text search across the timetable (subject/teacher/class/room)."""
    wd = _weekday(args.get("day")) if args.get("day") else None
    return ops.search_timetable(db, (args.get("query") or "").strip(), wd)


def _q_subject_info(db, user, args) -> dict:
    """Details of a subject: code, teachers, classes it is taught in."""
    return ops.get_subject_info(db, (args.get("subject") or "").strip())


def _q_user_profile(db, user, args) -> dict:
    """Profile of a named staff member, or the current user if no name given."""
    name = (args.get("name") or "").strip() or user.display_name
    return ops.get_user_details(db, name)


def _q_todays_overrides(db, user, args) -> dict:
    """All active changes/overrides applied to a given day (default today)."""
    td = _anchored_date(args.get("day", "today")) if args.get("day") else None
    return {"overrides": ops.get_active_overrides(db, td)}


def _q_school_overview(db, user, args) -> dict:
    """High-level school info: classes, subjects, overview, or admins."""
    return ops.search_school_info(db, (args.get("query") or "overview").strip())


def _q_next_bell(db, user, args) -> dict:
    """The live bell status: current period, next event, and countdown."""
    out = ops.get_today_status(db)
    try:
        out["current_period"] = ops.get_current_period(db)
    except Exception:
        pass
    return out


# ════════════════════════════════════════════════════════════════
#  WRITE HANDLERS  (two-phase: *_preview + *_commit)
# ════════════════════════════════════════════════════════════════
# Preview returns {"success":True,"preview":True,"summary":..,"tool":name} for a
# valid request (execute_tool then stores a PendingAction + needs_confirmation),
# or {"success":False,"reason":..} to reject. Commit performs the real write via
# timetable_ops (which re-runs the authoritative RBAC/scheduling checks).

def _w_reschedule_class_day_preview(db, user, args) -> dict:
    cls = (args.get("class_name") or "").strip()
    fr = _weekday(args.get("from_day"), default_today=False)
    to = _weekday(args.get("to_day"), default_today=False)
    if fr is None or to is None:
        return {"success": False, "reason": "Please name both the day to move FROM and the day to move TO (Mon–Fri)."}
    names = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]
    return {
        "success": True, "preview": True, "tool": "reschedule_class_day",
        "summary": f"Move all of {cls}'s lessons from {names[fr]} to {names[to]} (swapping the two days).",
    }


def _w_reschedule_class_day_commit(db, user, args) -> dict:
    fr = _weekday(args.get("from_day"), default_today=False)
    to = _weekday(args.get("to_day"), default_today=False)
    return ops.bulk_reschedule(db, user, (args.get("class_name") or "").strip(), fr, to)


def _w_adjust_bell_slot_preview(db, user, args) -> dict:
    slot = (args.get("slot") or "").strip()
    mins = _int(args.get("minutes"))
    if mins is None:
        return {"success": False, "reason": "Please say the new duration in minutes."}
    return {
        "success": True, "preview": True, "tool": "adjust_bell_slot",
        "summary": f"Set the '{slot}' bell slot to {mins} minutes (bell times after it will cascade).",
    }


def _w_adjust_bell_slot_commit(db, user, args) -> dict:
    wd = _weekday(args.get("day")) if args.get("day") else None
    return ops.modify_bell_time(
        db, user, (args.get("slot") or "").strip(), _int(args.get("minutes")) or 0,
        weekday=wd, reason=args.get("reason"), week=args.get("week"),
    )


def _w_running_late_preview(db, user, args) -> dict:
    cls = (args.get("class_name") or "").strip()
    mins = _int(args.get("minutes"))
    if mins is None:
        return {"success": False, "reason": "By how many minutes are you running late?"}
    return {
        "success": True, "preview": True, "tool": "running_late",
        "summary": f"Notify {cls} that you are running {mins} minutes late.",
    }


def _w_running_late_commit(db, user, args) -> dict:
    return ops.set_running_late(
        db, user, (args.get("class_name") or "").strip(), _int(args.get("minutes")) or 0,
        subject_code=args.get("subject"), period_number=_int(args.get("period")),
    )


def _w_request_cover_preview(db, user, args) -> dict:
    cls = (args.get("class_name") or "").strip()
    return {
        "success": True, "preview": True, "tool": "request_cover",
        "summary": f"Request a substitute to cover {cls}" + (
            f" period {args.get('period')}" if args.get("period") else "") + ".",
    }


def _w_request_cover_commit(db, user, args) -> dict:
    return ops.request_substitute(
        db, user, (args.get("class_name") or "").strip(),
        subject_code=args.get("subject"), period_number=_int(args.get("period")),
        reason=args.get("reason"),
    )


def _w_approve_request_preview(db, user, args) -> dict:
    if user.role.rank < Role.ACADEMIC_MASTER.rank:
        return {"success": False, "reason": "Only the Academic Master or higher can approve cover requests."}
    return {
        "success": True, "preview": True, "tool": "approve_request",
        "summary": f"Approve substitute request {args.get('request_id')}.",
    }


def _w_approve_request_commit(db, user, args) -> dict:
    return ops.approve_request(db, user, (args.get("request_id") or "").strip())


def _w_broadcast_preview(db, user, args) -> dict:
    msg = (args.get("message") or "").strip()
    return {
        "success": True, "preview": True, "tool": "broadcast_announcement",
        "summary": f"Broadcast to ALL class displays: \"{msg}\".",
    }


def _w_broadcast_commit(db, user, args) -> dict:
    return ops.broadcast_announcement(db, user, (args.get("message") or "").strip())


def _w_stop_bell_preview(db, user, args) -> dict:
    return {
        "success": True, "preview": True, "tool": "stop_bell",
        "summary": "Stop/silence the bell now.",
    }


def _w_stop_bell_commit(db, user, args) -> dict:
    return ops.silence_bell(db, user, args.get("reason"))


# ════════════════════════════════════════════════════════════════
#  EXTRA TOOL DEFINITIONS  (handlers embedded; projected on install)
# ════════════════════════════════════════════════════════════════
EXTRA_TOOL_DEFS: list[dict[str, Any]] = [
    # ---------------- Query tools ----------------
    {
        "name": "current_datetime", "kind": "query",
        "description": (
            "The live system clock: the current time, day name, date, which week "
            "is active, whether it is a school day, and the period happening right "
            "now. Call this whenever you need to reason about 'now', 'today', "
            "'this week' vs 'next week', or how long until something."
        ),
        "parameters": {"type": "object", "properties": {}, "required": []},
        "handler": _q_current_datetime,
    },
    {
        "name": "teacher_timetable", "kind": "query",
        "description": "A named teacher's periods for a day (their schedule + brief profile).",
        "parameters": {"type": "object", "properties": {
            "teacher": {"type": "string", "description": "Teacher's name or partial name."},
            "day": {"type": "string", "enum": _DAY_ENUM, "description": "Which day. Defaults to today."},
            "week": {"type": "string", "enum": _WEEK_ENUM, "description": "'this' or 'next'. Defaults to this."},
        }, "required": ["teacher"]},
        "handler": _q_teacher_timetable,
    },
    {
        "name": "teacher_workload", "kind": "query",
        "description": "A teacher's total weekly workload: how many periods, by subject and class.",
        "parameters": {"type": "object", "properties": {
            "teacher": {"type": "string", "description": "Teacher's name."},
        }, "required": ["teacher"]},
        "handler": _q_teacher_workload,
    },
    {
        "name": "teacher_info", "kind": "query",
        "description": "A teacher's full profile: subjects taught, classes, contact details, workload.",
        "parameters": {"type": "object", "properties": {
            "teacher": {"type": "string", "description": "Teacher's name."},
        }, "required": ["teacher"]},
        "handler": _q_teacher_info,
    },
    {
        "name": "class_subjects", "kind": "query",
        "description": "Every subject a class takes and the teacher of each.",
        "parameters": {"type": "object", "properties": {
            "class_name": {"type": "string", "description": "Class name (e.g. 'Form 1A')."},
        }, "required": ["class_name"]},
        "handler": _q_class_subjects,
    },
    {
        "name": "class_week_timetable", "kind": "query",
        "description": "A class's full Monday–Friday weekly timetable (all periods, all days).",
        "parameters": {"type": "object", "properties": {
            "class_name": {"type": "string", "description": "Class name."},
        }, "required": ["class_name"]},
        "handler": _q_class_week_timetable,
    },
    {
        "name": "class_now", "kind": "query",
        "description": "What a specific class is doing at this exact moment.",
        "parameters": {"type": "object", "properties": {
            "class_name": {"type": "string", "description": "Class name."},
        }, "required": ["class_name"]},
        "handler": _q_class_now,
    },
    {
        "name": "period_at_time", "kind": "query",
        "description": "What is scheduled at a specific clock time (HH:MM, 24h) today; add a class to name the subject/teacher.",
        "parameters": {"type": "object", "properties": {
            "time": {"type": "string", "description": "Clock time HH:MM (e.g. '10:30')."},
            "class_name": {"type": "string", "description": "OPTIONAL class to name the subject/teacher in that slot."},
        }, "required": ["time"]},
        "handler": _q_period_at_time,
    },
    {
        "name": "available_teachers", "kind": "query",
        "description": "Which teachers are free at a given period and day.",
        "parameters": {"type": "object", "properties": {
            "period": {"type": "integer", "description": "Period number (1-9)."},
            "day": {"type": "string", "enum": _DAY_ENUM, "description": "Which day. Defaults to today."},
        }, "required": ["period"]},
        "handler": _q_available_teachers,
    },
    {
        "name": "room_availability", "kind": "query",
        "description": "Whether a room or class is free at a given period and day.",
        "parameters": {"type": "object", "properties": {
            "room": {"type": "string", "description": "Room or class name."},
            "period": {"type": "integer", "description": "Period number (1-9)."},
            "day": {"type": "string", "enum": _DAY_ENUM, "description": "Which day. Defaults to today."},
        }, "required": ["room", "period"]},
        "handler": _q_room_availability,
    },
    {
        "name": "unassigned_slots", "kind": "query",
        "description": "Timetable slots that currently have no teacher assigned (gaps to fill).",
        "parameters": {"type": "object", "properties": {
            "day": {"type": "string", "enum": _DAY_ENUM, "description": "OPTIONAL single day. Defaults to the whole week."},
        }, "required": []},
        "handler": _q_unassigned_slots,
    },
    {
        "name": "pending_requests", "kind": "query",
        "description": "All open substitute/cover requests awaiting approval.",
        "parameters": {"type": "object", "properties": {}, "required": []},
        "handler": _q_pending_requests,
    },
    {
        "name": "search_timetable", "kind": "query",
        "description": "Free-text search across the timetable by subject, teacher, class or room.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "What to search for."},
            "day": {"type": "string", "enum": _DAY_ENUM, "description": "OPTIONAL single day."},
        }, "required": ["query"]},
        "handler": _q_search_timetable,
    },
    {
        "name": "subject_info", "kind": "query",
        "description": "Details of a subject: code, which teachers teach it, and in which classes.",
        "parameters": {"type": "object", "properties": {
            "subject": {"type": "string", "description": "Subject name or code."},
        }, "required": ["subject"]},
        "handler": _q_subject_info,
    },
    {
        "name": "user_profile", "kind": "query",
        "description": "Profile of a named staff member; with no name, the current user's own profile.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string", "description": "OPTIONAL staff name. Defaults to you."},
        }, "required": []},
        "handler": _q_user_profile,
    },
    {
        "name": "todays_overrides", "kind": "query",
        "description": "All active changes/overrides applied to a given day (default today).",
        "parameters": {"type": "object", "properties": {
            "day": {"type": "string", "enum": _DAY_ENUM, "description": "Which day. Defaults to today."},
        }, "required": []},
        "handler": _q_todays_overrides,
    },
    {
        "name": "school_overview", "kind": "query",
        "description": "High-level school information: list classes, list subjects, overview, or admins.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "enum": ["classes", "subjects", "overview", "admins"],
                      "description": "What to list. Defaults to overview."},
        }, "required": []},
        "handler": _q_school_overview,
    },
    {
        "name": "next_bell", "kind": "query",
        "description": "The live bell status: the current period, the next bell event, and the countdown to it.",
        "parameters": {"type": "object", "properties": {}, "required": []},
        "handler": _q_next_bell,
    },

    # ---------------- Write tools (two-phase) ----------------
    {
        "name": "reschedule_class_day", "kind": "write",
        "description": (
            "Move/swap ALL of a class's lessons from one weekday to another (e.g. "
            "move Monday's Form 2C lessons to Wednesday). Use for a whole-day move, "
            "not a single period."
        ),
        "parameters": {"type": "object", "properties": {
            "class_name": {"type": "string", "description": "Class name."},
            "from_day": {"type": "string", "enum": _DAY_ENUM, "description": "Day to move lessons FROM."},
            "to_day": {"type": "string", "enum": _DAY_ENUM, "description": "Day to move lessons TO."},
            "reason": {"type": "string", "description": "Reason (shown on displays)."},
        }, "required": ["class_name", "from_day", "to_day"]},
        "handler": _w_reschedule_class_day_preview,
        "commit": _w_reschedule_class_day_commit,
    },
    {
        "name": "adjust_bell_slot", "kind": "write",
        "description": (
            "Change the duration of a BELL SLOT — a break, lunch, assembly, or a "
            "period's bell window — by setting its new length in minutes. Times "
            "after it cascade automatically."
        ),
        "parameters": {"type": "object", "properties": {
            "slot": {"type": "string", "description": "Bell-slot name (e.g. 'Break', 'Lunch', 'Assembly')."},
            "minutes": {"type": "integer", "description": "New duration in minutes."},
            "day": {"type": "string", "enum": _DAY_ENUM, "description": "Which day. Defaults to today."},
            "week": {"type": "string", "enum": _WEEK_ENUM, "description": "'this' or 'next'. Defaults to this."},
            "reason": {"type": "string", "description": "Reason."},
        }, "required": ["slot", "minutes"]},
        "handler": _w_adjust_bell_slot_preview,
        "commit": _w_adjust_bell_slot_commit,
    },
    {
        "name": "running_late", "kind": "write",
        "description": "Tell a class you are running late by N minutes (notifies the display and records the late shift).",
        "parameters": {"type": "object", "properties": {
            "class_name": {"type": "string", "description": "Class name."},
            "minutes": {"type": "integer", "description": "Minutes late."},
            "period": {"type": "integer", "description": "OPTIONAL period number."},
            "subject": {"type": "string", "description": "OPTIONAL subject code."},
        }, "required": ["class_name", "minutes"]},
        "handler": _w_running_late_preview,
        "commit": _w_running_late_commit,
    },
    {
        "name": "request_cover", "kind": "write",
        "description": "Request a substitute teacher to cover a class period (creates a cover request for approval).",
        "parameters": {"type": "object", "properties": {
            "class_name": {"type": "string", "description": "Class name."},
            "period": {"type": "integer", "description": "OPTIONAL period number."},
            "subject": {"type": "string", "description": "OPTIONAL subject code."},
            "reason": {"type": "string", "description": "Reason cover is needed."},
        }, "required": ["class_name"]},
        "handler": _w_request_cover_preview,
        "commit": _w_request_cover_commit,
    },
    {
        "name": "approve_request", "kind": "write",
        "description": "Approve a pending substitute/cover request by its id (Academic Master or higher).",
        "parameters": {"type": "object", "properties": {
            "request_id": {"type": "string", "description": "The pending request id."},
        }, "required": ["request_id"]},
        "handler": _w_approve_request_preview,
        "commit": _w_approve_request_commit,
    },
    {
        "name": "broadcast_announcement", "kind": "write",
        "description": "Broadcast a message to EVERY class display at once (school-wide announcement).",
        "parameters": {"type": "object", "properties": {
            "message": {"type": "string", "description": "Text to display on all class screens."},
        }, "required": ["message"]},
        "handler": _w_broadcast_preview,
        "commit": _w_broadcast_commit,
    },
    {
        "name": "stop_bell", "kind": "write",
        "description": "Stop/silence the bell immediately (e.g. cancel a ringing emergency or stuck bell).",
        "parameters": {"type": "object", "properties": {
            "reason": {"type": "string", "description": "OPTIONAL reason."},
        }, "required": []},
        "handler": _w_stop_bell_preview,
        "commit": _w_stop_bell_commit,
    },
]


# ════════════════════════════════════════════════════════════════
#  INSTALLER
# ════════════════════════════════════════════════════════════════

def install() -> int:
    """Append the extended tools to the live agent catalogue and re-project.

    Idempotent: tools already present (by name) are skipped, so calling it more
    than once is safe. Returns the number of tools added.
    """
    from app.services import agent  # imported here so this file compiles stand-alone

    if getattr(agent, "_EXTENDED_TOOLS_INSTALLED", False):
        return 0

    existing = {d["name"] for d in agent.TOOL_DEFS}
    added = [d for d in EXTRA_TOOL_DEFS if d["name"] not in existing]
    if added:
        agent.TOOL_DEFS.extend(added)
        # Re-project so the model-facing TOOLS and executor-facing TOOL_SPECS
        # (read at call time by _call_llm / execute_tool / run_agent) include the
        # new tools, with handlers/commits wired straight from the def dicts.
        agent.TOOLS = agent._project_tools(agent.TOOL_DEFS)
        agent.TOOL_SPECS = agent._project_specs(agent.TOOL_DEFS)

    agent._EXTENDED_TOOLS_INSTALLED = True
    return len(added)


def enable_model_formatting() -> None:
    """Opt-in: let the (strong, online) model present tool data itself.

    SmartBell's default run_agent renders tabular results in code and suppresses
    any table the model emits — a safety net for the small 3B model. With a
    capable online model (70B) you can hand presentation back to the model:
    this neutralises the code-rendering backstop so the model formats timetables
    and lists from the raw tool JSON.

    WARNING: only enable this when the strong online model is active. A 3B model
    may hallucinate rows when formatting. The connectivity-aware router should
    call this in ONLINE mode and call ``disable_model_formatting`` when it falls
    back to the local 3B.
    """
    from app.services import agent
    if not hasattr(agent, "_ORIG_FORMAT_QUERY_RESULT"):
        agent._ORIG_FORMAT_QUERY_RESULT = agent.format_query_result
        agent._ORIG_CONTAINS_MD_TABLE = agent._contains_markdown_table
    agent.format_query_result = lambda *a, **k: None       # don't force a code table
    agent._contains_markdown_table = lambda content: False  # allow model's tables


def disable_model_formatting() -> None:
    """Restore SmartBell's deterministic code-rendering backstop (offline/3B)."""
    from app.services import agent
    if hasattr(agent, "_ORIG_FORMAT_QUERY_RESULT"):
        agent.format_query_result = agent._ORIG_FORMAT_QUERY_RESULT
        agent._contains_markdown_table = agent._ORIG_CONTAINS_MD_TABLE
