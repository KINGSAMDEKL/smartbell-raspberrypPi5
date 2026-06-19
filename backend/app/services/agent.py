"""
Agent Engine — Redesigned for Qwen 2.5 3B Instruct.

Architecture:
  1. 15 consolidated tools (broad, smart) instead of 32 narrow ones
  2. Pure model-driven tool selection (no keyword fallback)
  3. Weekend-safe schedule lookups (named days ALWAYS work)
  4. Word-by-word streaming with 20ms delay
  5. Context overflow handling
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.db_models import User
from app.models.enums import EventType, Role
from app.services.context import build_system_prompt
from app.services import pending_actions
from app.services.formatting import format_query_result
# Module-attribute import (NOT `from ... import push_*`) so the push_* wrappers
# are always resolved as `notifier.push_*` at call time. This keeps push-on-
# success wiring (tasks 9.x) consistent and lets tests/monkeypatches that
# replace `notifier.push_class_update` etc. take effect (task 9.1).
from app.services import notifier
from app.services.validation_service import validate_teacher_action
from app.services.timetable_ops import (
    approve_request,
    assign_teacher_to_class,
    broadcast_announcement,
    cancel_class_day,
    cancel_period,
    enumerate_cancelable_periods,
    get_period_at_time,
    is_day_reachable,
    extend_period,
    find_teacher_for_subject,
    get_available_teachers,
    get_bell_schedule,
    get_class_current_period,
    get_class_subjects,
    get_class_timetable,
    get_command_history,
    get_current_period,
    get_pending_requests,
    get_room_availability,
    get_schedule_changes,
    get_staff_directory,
    get_subject_info,
    get_teacher_info,
    get_teacher_schedule,
    get_today_status,
    get_user_details,
    get_weekly_timetable,
    list_all_teachers,
    modify_bell_time,
    postpone_period,
    request_substitute,
    search_school_info,
    send_announcement,
    set_running_late,
    set_self_study,
    shorten_period,
    silence_bell,
    swap_class_days,
    swap_periods,
)


# ════════════════════════════════════════════════════════════════
#  TOOL CATALOGUE — single source of truth (Task 2.1)
# ════════════════════════════════════════════════════════════════
#
# `TOOL_DEFS` is the ONE authoritative list of tool specifications. Both the
# model-facing `TOOLS` list and the executor-facing `TOOL_SPECS` map are
# *projected* from it (see below), so the advertised `required` list and the
# validated `required` list can never drift (Requirements 2.4, 2.5, 20.4).
#
# Each entry follows the design's ToolSpec shape:
#   {
#     "name": str,
#     "description": str,            # purpose + when-to-select
#     "parameters": { JSON Schema object — explicit "type" per param,
#                     "enum" for every fixed-value param, accurate "required" },
#     "kind": "query" | "write" | "control",
#     "handler": Callable | None,    # Phase-1 / read dispatch — attached later
#     "commit":  Callable | None,    # Phase-2 commit (write tools only) — attached later
#   }
#
# Handler/commit attachment is deferred to later tasks (3.x query handlers,
# 4.x write handlers + the confirm_action commit path). They are `None`
# placeholders here. Later tasks attach the real callables by name through the
# `register_handler()` registration helper below, which mutates both TOOL_DEFS
# and the projected TOOL_SPECS in place. This keeps the module importable today
# while giving downstream tasks a single, name-keyed seam to fill in.

# Reusable enum vocabularies (kept here so they cannot drift between tools).
_DAY_ENUM = ["today", "mon", "tue", "wed", "thu", "fri"]
_WEEK_ENUM = ["this", "next"]

TOOL_DEFS: list[dict[str, Any]] = [
    # ---- Query tools (read-only, run immediately) ----
    {
        "name": "lookup_timetable",
        "kind": "query",
        "description": (
            "Class or teacher timetable for a named day or the whole week. "
            "Select when the user asks to see a schedule/timetable for a class, "
            "a teacher, or themselves. For a WHOLE week ('my periods next week', "
            "'Form 1A's week'), make ONE call with scope='week' (plus week='next' "
            "if planning) — do NOT call this once per weekday."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "who": {"type": "string", "description": "Class name (e.g. 'Form 2C'), a teacher name, or 'me'."},
                "day": {"type": "string", "enum": _DAY_ENUM, "description": "Which day. Defaults to today."},
                "scope": {"type": "string", "enum": ["day", "week"], "description": "Single day or the whole week. Defaults to day."},
                "week": {"type": "string", "enum": _WEEK_ENUM, "description": "Which week: 'this' (live) or 'next' (planning). Defaults to this."},
                "subject": {"type": "string", "description": "OPTIONAL. The specific subject the user is asking about (e.g. 'Mathematics', 'Physics'). Set this whenever the user asks whether/when a PARTICULAR subject occurs ('is there maths tomorrow?', 'when is Physics?') so only that subject's period(s) are returned instead of the whole day."},
                "period": {"type": "integer", "description": "OPTIONAL. A single period number (1-9). Set this when the user asks about ONE specific period ('what is in period 3?') so only that period is returned."},
                "date": {"type": "string", "description": "OPTIONAL. An explicit calendar date as YYYY-MM-DD (e.g. '2026-06-20'). Set this when the user names a date rather than a weekday; it overrides 'day' and 'week'."},
            },
            "required": ["who"],
        },
        "handler": None,
    },
    {
        "name": "lookup_person",
        "kind": "query",
        "description": "A staff member's profile and contact details (email, phone, role, subjects, workload).",
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Person's name or partial name."},
            },
            "required": ["name"],
        },
        "handler": None,
    },
    {
        "name": "lookup_subject",
        "kind": "query",
        "description": "Who teaches a subject and in which classes. Select for 'who teaches X'. Add 'class_name' to ask who teaches it IN a specific class.",
        "parameters": {
            "type": "object",
            "properties": {
                "subject": {"type": "string", "description": "Subject name or code (e.g. 'Physics', 'MATH')."},
                "class_name": {"type": "string", "description": "OPTIONAL. Restrict to one class (e.g. 'Form 3A') to answer 'who teaches X in Form 3A'."},
            },
            "required": ["subject"],
        },
        "handler": None,
    },
    {
        "name": "school_status",
        "kind": "query",
        "description": "What is happening RIGHT NOW, or at a SPECIFIC clock time. Without arguments: school-wide status (current period, next event, active changes). With class_name: what THAT class is doing right now. With at_time (HH:MM): what is scheduled at that time today ('what's on at 10:30?', 'which period is 11:15?') — add class_name to name the subject/teacher in that slot.",
        "parameters": {
            "type": "object",
            "properties": {
                "class_name": {"type": "string", "description": "OPTIONAL. A class (e.g. 'Form 3A') to report what it is doing right now (or in the at_time slot)."},
                "at_time": {"type": "string", "description": "OPTIONAL. A clock time as HH:MM (24h, e.g. '10:30'). Set this when the user asks what is happening at a specific time rather than now."},
            },
            "required": [],
        },
        "handler": None,
    },
    {
        "name": "bell_schedule",
        "kind": "query",
        "description": "Daily bell timing: assembly, period, break, lunch, and end times. Use 'day'/'week' for another day or next week.",
        "parameters": {
            "type": "object",
            "properties": {
                "day": {"type": "string", "enum": _DAY_ENUM, "description": "Which day's bell times. Defaults to today."},
                "week": {"type": "string", "enum": _WEEK_ENUM, "description": "Which week: 'this' (live) or 'next' (planning). Defaults to this."},
            },
            "required": [],
        },
        "handler": None,
    },
    {
        "name": "list_staff",
        "kind": "query",
        "description": "Staff list with roles and workload.",
        "parameters": {
            "type": "object",
            "properties": {
                "role_filter": {
                    "type": "string",
                    "enum": ["all", "teacher", "admin", "leadership"],
                    "description": "Filter the staff list by role. Defaults to all.",
                },
            },
            "required": [],
        },
        "handler": None,
    },
    {
        "name": "search_info",
        "kind": "query",
        "description": "General school info: list classes, list subjects, school overview, or admins. Add 'class_name' to list the subjects (and their teachers) that ONE class takes.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "enum": ["classes", "subjects", "overview", "admins"],
                    "description": "What general information to retrieve.",
                },
                "class_name": {"type": "string", "description": "OPTIONAL. A class (e.g. 'Form 1A') to list the subjects it takes and who teaches each."},
            },
            "required": [],
        },
        "handler": None,
    },
    {
        "name": "check_availability",
        "kind": "query",
        "description": (
            "Report ONLY who or what is free at a period and day. Use this to SEE availability. "
            "Do NOT use it to arrange a substitute — to obtain cover use manage_request."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "period": {"type": "integer", "description": "Period number (1-9)."},
                "day": {"type": "string", "enum": _DAY_ENUM, "description": "Which day. Defaults to today."},
                "week": {"type": "string", "enum": _WEEK_ENUM, "description": "Which week: 'this' or 'next'. Defaults to this."},
                "room": {"type": "string", "description": "Optional room/class to check."},
            },
            "required": ["period"],
        },
        "handler": None,
    },
    {
        "name": "get_history",
        "kind": "query",
        "description": "Recent action / command-log records.",
        "parameters": {
            "type": "object",
            "properties": {
                "user": {"type": "string", "description": "Optional user to filter by."},
                "limit": {"type": "integer", "description": "Maximum number of records to return."},
            },
            "required": [],
        },
        "handler": None,
    },
    {
        "name": "list_changes",
        "kind": "query",
        "description": (
            "List schedule CHANGES and EVENTS (postponements, cancellations, swaps, bell "
            "changes, holidays, early closures) for a week or a day. Select when the user asks "
            "'what changed', 'what's different', 'any changes/events' this week or next week, or "
            "for a particular class."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "week": {"type": "string", "enum": _WEEK_ENUM, "description": "Which week: 'this' (live) or 'next' (planning). Defaults to this."},
                "day": {"type": "string", "enum": _DAY_ENUM, "description": "Optional single day. Defaults to the whole week."},
                "class_name": {"type": "string", "description": "Optional class to filter by (e.g. 'Form 2C'). School-wide events are always included."},
            },
            "required": [],
        },
        "handler": None,
    },
    # ---- Write tools (assistant confirms before committing; two-phase) ----
    {
        "name": "modify_period",
        "kind": "write",
        "description": (
            "Change a NUMBERED TEACHING PERIOD (Period 1-9) for a class: postpone, cancel, swap, "
            "extend or shorten its duration, or set it to self-study. Applies ONLY to a numbered "
            "teaching period — NOT to breaks, lunch, or assembly (use school_event with "
            "event_type=modify_bell for those). Do NOT use this for 'I'm running late' (use "
            "notify_class type=late) nor for a SUBSTITUTE / cover request (use manage_request "
            "action=request; cancelling is NOT arranging cover). 'minutes' is required for "
            "postpone/extend/shorten and 'swap_with' for swap; enforced with structured errors. "
            "BATCH / SCOPED: to apply an action to MANY periods at once (cancel, postpone, extend, "
            "shorten or self_study), OMIT 'period'. Then: set class_name to a class for all of that "
            "class's lessons; class_name='me' for all of YOUR own periods; class_name='all' (admins) "
            "for the whole school. Narrow with 'subject' (only that subject), 'day' (one weekday), "
            "week='this'/'next' with no day (the whole of this/next week), or 'after_period'=N (only "
            "periods after period N). 'minutes' is still required for batch postpone/extend/shorten. "
            "Examples: 'postpone all my Form 2B periods today by 15 minutes', 'self-study all my "
            "Physics periods next week', 'cancel all my sessions next week', 'cancel everything after "
            "period 3', 'cancel all of Monday's classes'. "
            "If the user names a SUBJECT but no period number (e.g. 'cancel the Mathematics period "
            "for Form 1B'), set 'subject' and OMIT 'period' — never guess a period number; the "
            "matching period(s) are found for you. "
            "Always include a brief 'reason' for cancel/postpone/move/extend — it is shown on the "
            "class displays; if the user gives none, ask for it before confirming."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["postpone", "cancel", "swap", "extend", "shorten", "self_study"], "description": "What to do to the period."},
                "class_name": {"type": "string", "description": "Class name (e.g. 'Form 2C'). For batch cancel use 'me' (your own periods) or 'all' (whole school, admins)."},
                "period": {"type": "integer", "description": "Period number (1-9). OMIT for a batch cancel of many periods."},
                "subject": {"type": "string", "description": "Subject, helps identify the period or limits a batch cancel to one subject."},
                "minutes": {"type": "integer", "description": "Minutes (required for postpone, extend, shorten)."},
                "swap_with": {"type": "integer", "description": "The other period number (required for swap)."},
                "after_period": {"type": "integer", "description": "OPTIONAL (batch cancel only). Cancel only periods numbered AFTER this one (e.g. after_period=3 cancels periods 4-9)."},
                "day": {"type": "string", "enum": _DAY_ENUM, "description": "Which day. Defaults to today."},
                "week": {"type": "string", "enum": _WEEK_ENUM, "description": "Which week to modify: 'this' (live) or 'next' (planning). Defaults to this. For a batch cancel, week='next' with no day means the whole of next week."},
                "reason": {"type": "string", "description": "Reason for the change."},
            },
            "required": ["action", "class_name"],
        },
        "handler": None,
        "commit": None,
    },
    {
        "name": "notify_class",
        "kind": "write",
        "description": (
            "Send a message to a class display. Use type=announcement for a general notice. Use "
            "type=late for 'I am running late' / 'tell the class I'm late' — this notifies the "
            "display AND records the late shift. notify_class with type=late is the SOLE owner of "
            "running-late. Set class_name to 'all' (or 'school') to announce to EVERY class."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "class_name": {"type": "string", "description": "Class name."},
                "message": {"type": "string", "description": "Text to display."},
                "type": {"type": "string", "enum": ["announcement", "late"], "description": "Kind of message. Defaults to announcement."},
            },
            "required": ["class_name", "message"],
        },
        "handler": None,
        "commit": None,
    },
    {
        "name": "ring_bell",
        "kind": "write",
        "description": "Manually ring the school bell with a pattern.",
        "parameters": {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "enum": ["SINGLE", "DOUBLE", "LONG", "MELODY", "CONTINUOUS"],
                    "description": "Bell ring pattern.",
                },
            },
            "required": ["pattern"],
        },
        "handler": None,
        "commit": None,
    },
    {
        "name": "manage_request",
        "kind": "write",
        "description": (
            "Arrange or request a substitute and manage cover requests. Use action=request for "
            "ANY phrasing of needing cover — 'I need/want a substitute', 'arrange cover', 'find me "
            "a sub', 'cover my period' — it creates the substitute request (this is NOT a "
            "cancellation; do not use modify_period for cover). Use approve/deny/pending to manage "
            "existing requests. To merely SEE who is free, use check_availability instead."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["request", "approve", "deny", "pending"], "description": "Cover-request action."},
                "class_name": {"type": "string", "description": "Class name."},
                "period": {"type": "integer", "description": "Period number."},
                "request_id": {"type": "string", "description": "Existing request id (for approve/deny)."},
                "reason": {"type": "string", "description": "Reason."},
            },
            "required": ["action"],
        },
        "handler": None,
        "commit": None,
    },
    {
        "name": "assign_teacher",
        "kind": "write",
        "description": "Assign a teacher to a subject in a class.",
        "parameters": {
            "type": "object",
            "properties": {
                "teacher_name": {"type": "string", "description": "Teacher's name."},
                "subject": {"type": "string", "description": "Subject."},
                "class_name": {"type": "string", "description": "Class name."},
            },
            "required": ["teacher_name", "subject", "class_name"],
        },
        "handler": None,
        "commit": None,
    },
    {
        "name": "school_event",
        "kind": "write",
        "description": (
            "School-wide events: cancel a class/whole day, change a BELL-SLOT duration, cancel "
            "assembly, STOP/silence the bell, declare a holiday, early closure. Use "
            "event_type=modify_bell to change the duration of a BELL SLOT — a short break, lunch, "
            "or assembly (e.g. 'shorten the break to 10 minutes', 'extend lunch'). Use "
            "event_type=stop_bell to STOP/silence a ringing bell ('stop the bell', 'silence the "
            "bell'). Use event_type=move_day with from_day/to_day to move/swap all of a class's "
            "lessons between two weekdays. The words 'break', 'lunch', 'assembly' point here, not "
            "to modify_period."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "event_type": {
                    "type": "string",
                    "enum": ["cancel_day", "modify_bell", "cancel_assembly", "stop_bell", "move_day", "holiday", "early_closure"],
                    "description": "Which school-wide event.",
                },
                "class_name": {"type": "string", "description": "Class (for cancel_day/move_day) or bell-slot name (for modify_bell)."},
                "date": {"type": "string", "description": "Date as YYYY-MM-DD. Defaults to today."},
                "week": {"type": "string", "enum": _WEEK_ENUM, "description": "Which week for a bell/day change: 'this' (live) or 'next' (planning). Defaults to this."},
                "minutes": {"type": "integer", "description": "New duration in minutes (for modify_bell)."},
                "from_day": {"type": "string", "enum": _DAY_ENUM, "description": "For move_day: the day to move lessons FROM."},
                "to_day": {"type": "string", "enum": _DAY_ENUM, "description": "For move_day: the day to move lessons TO (swaps the two days)."},
                "reason": {"type": "string", "description": "Reason."},
            },
            "required": ["event_type"],
        },
        "handler": None,
        "commit": None,
    },
    # ---- Control tool (commits a previously previewed write action) ----
    {
        "name": "confirm_action",
        "kind": "control",
        "description": (
            "Control tool. Commit a previously previewed write action that is awaiting "
            "confirmation. Select this only when the user explicitly confirms a pending preview "
            "(e.g. 'yes', 'go ahead', 'confirm'); the executor commits the stored pending action "
            "and triggers the push."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "pending_id": {"type": "string", "description": "The id of the pending action to commit. Optional — defaults to the most recent pending action in this chat."},
            },
            "required": [],
        },
        "handler": None,
    },
]


# ════════════════════════════════════════════════════════════════
#  PROJECTIONS — derived from TOOL_DEFS so they can never drift
# ════════════════════════════════════════════════════════════════

def _project_tools(defs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Model-facing catalogue: list of {"type":"function","function":{...}}."""
    return [
        {
            "type": "function",
            "function": {
                "name": d["name"],
                "description": d["description"],
                "parameters": d["parameters"],
            },
        }
        for d in defs
    ]


def _project_specs(defs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Executor-facing map: name -> {"required":[...], "handler":..., "commit"?:...}."""
    specs: dict[str, dict[str, Any]] = {}
    for d in defs:
        spec: dict[str, Any] = {
            "required": list(d["parameters"].get("required", [])),
            "handler": d.get("handler"),
        }
        # Write tools carry a Phase-2 commit callable slot (filled by tasks 4.x).
        if d.get("kind") == "write":
            spec["commit"] = d.get("commit")
        specs[d["name"]] = spec
    return specs


# `TOOLS` is sent to the model; `TOOL_SPECS` is used by the executor. Both come
# from the same `TOOL_DEFS`, guaranteeing the advertised and validated `required`
# lists are identical (Requirements 2.4, 2.5, 20.4).
TOOLS = _project_tools(TOOL_DEFS)
TOOL_SPECS = _project_specs(TOOL_DEFS)


def register_handler(name: str, handler=None, *, commit=None) -> None:
    """Attach a handler (and optionally a commit callable) to a tool by name.

    Later tasks (3.x query handlers, 4.x write handlers + confirm_action commit)
    call this to fill in the `None` placeholders. It updates both `TOOL_DEFS`
    (the source of truth) and the projected `TOOL_SPECS` in place so the two
    stay consistent.
    """
    spec = TOOL_SPECS.get(name)
    if spec is None:
        raise KeyError(f"No tool named '{name}' in the catalogue.")
    for d in TOOL_DEFS:
        if d["name"] == name:
            if handler is not None:
                d["handler"] = handler
                spec["handler"] = handler
            if commit is not None:
                d["commit"] = commit
                spec["commit"] = commit
            return


# ════════════════════════════════════════════════════════════════
#  HELPERS
# ════════════════════════════════════════════════════════════════

DAY_MAP = {"mon":0,"monday":0,"tue":1,"tuesday":1,"wed":2,"wednesday":2,"thu":3,"thursday":3,"fri":4,"friday":4,"today":None}

def _day_to_weekday(day_str):
    if not day_str: return None
    d = day_str.lower().strip()
    # Handle "next monday", "this tuesday"
    d = d.replace("next ", "").replace("this ", "").replace("upcoming ", "")
    if d in DAY_MAP: return DAY_MAP[d]
    for k,v in DAY_MAP.items():
        if d.startswith(k[:3]): return v
    # Handle "tomorrow"
    if "tomorrow" in d:
        tw = (date.today() + timedelta(days=1)).weekday()
        return tw if tw <= 4 else 0
    return None

def _weekday_to_date(weekday):
    if weekday is None: return None
    today = date.today()
    diff = weekday - today.weekday()
    if diff < 0: diff += 7
    return today + timedelta(days=diff) if diff else today


def _week_anchored_date(weekday, next_week: bool = False):
    """Resolve a weekday (0=Mon … 4=Fri) to a concrete date in THIS or NEXT week.

    Unlike ``_weekday_to_date`` (which rolls forward to the *next* occurrence of
    a weekday), this anchors to the relevant week's Monday. That makes a named
    weekday stable regardless of what day it is today, and makes ``next_week``
    land EXACTLY one week ahead — fixing the bug where, mid-week, a named day was
    already rolled to next week and the extra ``+7`` for next-week then pushed it
    a whole week too far (landing on an ungenerated week → empty timetable).

    Returns ``None`` for an unknown/weekend weekday so callers can ask which day.
    """
    if weekday is None:
        return None
    today = date.today()
    monday = today - timedelta(days=today.weekday())
    if next_week:
        monday += timedelta(days=7)
    return monday + timedelta(days=weekday)

def _is_class_name(who):
    return bool(re.match(r'(?:form|f)\s*\d', who.lower().strip()))


# Light subject aliases so a casual term matches the seeded subject names
# (e.g. "maths"/"math" → "Basic Mathematics", "bio" → "Biology").
_SUBJECT_ALIASES = {
    "maths": "math", "mathematics": "math", "bio": "biology", "chem": "chemistry",
    "phy": "physics", "geo": "geography", "kis": "kiswahili", "eng": "english",
    "civics": "civic", "compute": "computer", "ict": "computer",
}


def _subject_matches(row_subject: str, query: str) -> bool:
    """True if a timetable row's subject matches the user's subject term.

    Matches on the query being contained in the subject name (after a light
    alias), e.g. "maths"→"math" in "Basic Mathematics". The reverse direction is
    deliberately NOT used, so an unrelated longer word ("astrophysics") cannot
    falsely match a real subject ("Physics").
    """
    rs = (row_subject or "").lower()
    q = (query or "").lower().strip()
    if not q or not rs:
        return False
    q = _SUBJECT_ALIASES.get(q, q)
    return q in rs


def _filter_class_timetable(rows: list[dict], subject_q: str = "", period: int | None = None) -> list[dict]:
    """Apply optional subject and/or single-period filters to day rows.

    Returns the focused subset so the assistant answers the exact question
    ('what is in period 3?', 'is there maths?') instead of dumping the whole day.
    """
    out = []
    for r in rows:
        if r.get("error"):
            continue
        if period is not None and r.get("period") != period:
            continue
        if subject_q and not (isinstance(r.get("period"), int) and _subject_matches(r.get("subject", ""), subject_q)):
            continue
        out.append(r)
    return out


# ════════════════════════════════════════════════════════════════
#  TOOL EXECUTOR
# ════════════════════════════════════════════════════════════════

log = logging.getLogger(__name__)


# Sentinel conversation id used when a caller does not supply one (e.g. some
# unit tests or non-chat call sites). The chat path (task 6.3) passes the real
# ``conversation_id`` so a preview's pending action is scoped to the chat that
# created it. The sentinel keeps such callers working: their previews are stored
# under a single shared bucket they can still confirm against.
_DEFAULT_CONVERSATION_ID = "default"


# Executor error *codes* (from execute_tool's envelope) that must never be shown
# to the user. Handler-level errors use a human string under "error" (e.g. "No
# class matching 'X'. Available: …") and are intentionally left untouched so the
# model can relay that helpful message.
_EXECUTOR_ERROR_CODES = {"missing_parameter", "unknown_tool", "not_implemented", "tool_exception"}

# Plain-language phrasing for a missing parameter, so the model asks a friendly
# question instead of ever seeing the raw field name.
_MISSING_PARAM_PHRASES = {
    "period": "which period (1\u20139)",
    "class_name": "which class",
    "who": "which class or teacher",
    "subject": "which subject",
    "day": "which day",
    "minutes": "how many minutes",
    "swap_with": "which other period to swap with",
    "teacher_name": "which teacher",
    "message": "what message to send",
    "pattern": "which bell pattern",
    "action": "what you would like to do",
    "event_type": "which kind of event",
    "name": "whose name",
}


def _sanitize_result_for_model(result: Any) -> Any:
    """Replace internal executor error envelopes with a plain instruction before
    the result is handed to the model, so technical jargon (error codes, tool
    names, parameter field names) can never leak into the user-facing reply.

    Only the executor's own error *codes* are rewritten; handler results and
    human-readable handler errors pass through unchanged (R: ambiguity is handled
    without revealing technicalities).
    """
    if not isinstance(result, dict):
        return result
    err = result.get("error")
    if err not in _EXECUTOR_ERROR_CODES:
        return result
    if err == "missing_parameter":
        wants = [
            _MISSING_PARAM_PHRASES.get(p, p.replace("_", " "))
            for p in (result.get("missing") or [])
        ]
        ask = " and ".join(wants) if wants else "a little more detail"
        return {"note": f"Politely ask the user to clarify {ask}. Do not mention any technical detail."}
    if err == "unknown_tool":
        return {"note": "Tell the user you did not quite understand and ask them to rephrase, in one friendly sentence."}
    return {"note": result.get("message") or "Tell the user the request could not be completed right now."}


def execute_tool(
    db: Session,
    user: User,
    tool_name: str,
    args: dict,
    *,
    conversation_id: str | None = None,
) -> dict:
    """Total tool dispatcher — validates, dispatches, and NEVER raises.

    Follows the design's "Thrust 1.B — Tool Executor" pseudocode, extended with
    the two-phase preview/confirm seam (Thrust 1.B.2):

      1. Unknown tool      -> {"error": "unknown_tool", ...}        (R2.6)
      2. Missing required  -> {"error": "missing_parameter", ...}   (R2.7)
      3. Handler is None   -> {"error": "not_implemented", ...}     (transitional)
      4. Handler raises    -> logged + {"error": "tool_exception"}  (R4.5)
      5. WRITE tool + VALID preview (handler returned preview=True, success=True)
         -> store a PendingAction and return a ``needs_confirmation`` envelope.
            Commit NOTHING, push NOTHING (R6.7, R6.10, R11.6).
      6. WRITE tool + rejection / error / direct read-only result
         -> return the handler result UNCHANGED, store NO PendingAction (R6.12).
      7. QUERY / CONTROL tool -> return the handler result unchanged.

    The function is *total*: every input path returns a structured ``dict`` and
    no exception is ever propagated to the caller (R20.1).

    ``conversation_id`` scopes a stored preview to the chat that created it. It
    is optional for backward compatibility; when ``None`` the module-level
    ``_DEFAULT_CONVERSATION_ID`` sentinel is used so non-chat callers still work.
    The chat path (task 6.3) supplies the real conversation id.

    Transitional note: handlers are attached by later tasks (3.x query handlers,
    4.x write handlers, 4.10 confirm_action commit) via ``register_handler``.
    Until a tool's handler is attached, ``spec["handler"]`` is ``None`` and we
    return a structured ``not_implemented`` error instead of crashing — this
    keeps the dispatcher total today. ``confirm_action`` (a CONTROL tool with no
    ``commit`` slot) is gated by this path until its handler arrives in task 4.10;
    it is never treated as a write-preview here.
    """
    spec = TOOL_SPECS.get(tool_name)
    if spec is None:
        return {
            "error": "unknown_tool",
            "tool": tool_name,
            "message": f"No tool named '{tool_name}'.",
        }  # R2.6

    missing = [p for p in spec["required"] if args.get(p) in (None, "")]
    if missing:
        return {
            "error": "missing_parameter",
            "tool": tool_name,
            "missing": missing,
            "message": f"Missing required parameter(s): {', '.join(missing)}.",
        }  # R2.7

    handler = spec.get("handler")
    if handler is None:
        # Transitional placeholder — real handler arrives in tasks 3.x/4.x/4.10.
        return {
            "error": "not_implemented",
            "tool": tool_name,
            "message": "This tool is not yet available.",
        }

    # CONTROL-tool arg injection (task 4.10): confirm_action needs the
    # conversation id to consume the right conversation's pending action, but the
    # (db, user, args) handler signature carries no such parameter. We inject the
    # resolved conversation id into the args here, before dispatch, so the handler
    # can read it back out. This keeps the seam explicit and unit-testable.
    if tool_name == "confirm_action":
        args["conversation_id"] = conversation_id or _DEFAULT_CONVERSATION_ID

    try:
        result = handler(db, user, args)
    except Exception:
        log.exception("tool %s failed", tool_name)
        return {
            "error": "tool_exception",
            "tool": tool_name,
            "message": "The action could not be completed.",
        }  # R4.5 (never raises)

    # A tool is a WRITE tool iff its spec carries a "commit" slot (only write
    # tools do — see _project_specs). CONTROL tools (confirm_action) and QUERY
    # tools have no "commit" key, so they fall straight through to the unchanged
    # return below.
    is_write = "commit" in spec

    if (
        is_write
        and isinstance(result, dict)
        and result.get("preview") is True
        and result.get("success") is True
    ):
        # Phase 1: a valid, uncommitted preview. Store a PendingAction and return
        # the needs_confirmation envelope. Nothing is committed; nothing is pushed
        # (R6.7, R6.10, R11.6). The Phase-2 commit happens later via confirm_action
        # (task 4.10), which consumes the stored action.
        pending_id = pending_actions.create(
            conversation_id or _DEFAULT_CONVERSATION_ID,
            tool_name,
            args,
            result["summary"],
        )
        return {
            "status": "needs_confirmation",
            "pending_id": pending_id,
            "action_summary": result["summary"],
            "tool": tool_name,
        }

    # Write rejection / error / direct read-only result (e.g. manage_request
    # "pending" listing) and all query/control results: return UNCHANGED and
    # create NO PendingAction (R6.12). Rejected/validation-failed writes never
    # become pending and never reach commit.
    return result


def _legacy_execute_tool(db: Session, user: User, tool_name: str, args: dict) -> dict:
    """PRESERVED legacy if/elif dispatch — NOT wired into the new executor.

    This is the original ``execute_tool`` body, kept verbatim (under a private
    name) so the per-tool mapping logic is not lost. Tasks 3.x (query handlers)
    and 4.x (write handlers + the confirm_action commit path) will extract this
    logic into thin per-tool handler functions and attach them via
    ``register_handler``. It is intentionally uncalled today and uses the old
    tool names (``lookup_schedule``, ``modify_schedule``) — the authoritative
    behavior also lives in the design doc and in version control.
    """
    try:
        if tool_name == "lookup_schedule":
            who = args.get("who", "").strip()
            day_str = args.get("day", "today")
            week = args.get("week", False)
            weekday = _day_to_weekday(day_str)
            if weekday is None:
                wd = date.today().weekday()
                weekday = wd if wd <= 4 else None
            target_date = _weekday_to_date(weekday)

            if _is_class_name(who):
                if week: return get_weekly_timetable(db, who)
                if target_date is None:
                    return {"message": "Today is a weekend. Which day would you like? (Monday-Friday)"}
                data = get_class_timetable(db, who, target_date)
                return {"timetable": data} if data else {"message": "No timetable found."}
            else:
                if who.lower() in ("me","my","mine","my schedule"):
                    if week:
                        weekly = {}
                        for wd in range(5):
                            s = get_teacher_schedule(db, user, _weekday_to_date(wd))
                            if s: weekly[["Mon","Tue","Wed","Thu","Fri"][wd]] = s
                        return {"teacher": user.display_name, "weekly": weekly}
                    if target_date is None:
                        return {"message": "Today is a weekend. Which day would you like?"}
                    data = get_teacher_schedule(db, user, target_date)
                    return {"schedule": data} if data else {"message": "No periods for this day."}
                else:
                    return get_teacher_info(db, who, target_date)

        elif tool_name == "lookup_person":
            return get_user_details(db, args.get("name", ""))

        elif tool_name == "lookup_subject":
            return get_subject_info(db, args.get("subject", ""))

        elif tool_name == "school_status":
            status = get_today_status(db)
            status["current_period_detail"] = get_current_period(db)
            return status

        elif tool_name == "bell_schedule":
            return get_bell_schedule(db)

        elif tool_name == "list_staff":
            return get_staff_directory(db, args.get("role_filter"))

        elif tool_name == "search_info":
            return search_school_info(db, args.get("query", "overview"))

        elif tool_name == "check_availability":
            period_num = args.get("period", 1)
            weekday = _day_to_weekday(args.get("day", "today"))
            if weekday is None:
                weekday = date.today().weekday()
                if weekday > 4: weekday = 0
            room = args.get("room")
            if room: return get_room_availability(db, room, period_num, weekday)
            return get_available_teachers(db, period_num, weekday)

        elif tool_name == "get_history":
            return get_command_history(db, args.get("user"), args.get("limit", 10))

        elif tool_name == "modify_schedule":
            action = args.get("action", "").lower()
            cn = args.get("class_name", "")
            pn = args.get("period")
            subj = args.get("subject")
            mins = args.get("minutes", 10)
            reason = args.get("reason")

            # Weekend check — suggest next weekday
            today = date.today()
            if today.weekday() > 4:
                day_str = args.get("day")
                if not day_str or day_str == "today":
                    return {"success": False, "reason": "Today is a weekend. Please specify which day you want to modify (e.g., 'Monday' or 'next Monday'). I can modify this week or next week's timetable."}

            if action == "postpone": return postpone_period(db, user, cn, subj, pn, mins, reason=reason)
            elif action == "cancel": return cancel_period(db, user, cn, subj, pn, reason=reason)
            elif action == "swap": return swap_periods(db, user, cn, pn or 1, args.get("swap_with", 2))
            elif action == "late": return set_running_late(db, user, cn, mins, subj, pn)
            return {"error": f"Unknown action: {action}. Use: postpone, cancel, swap, late"}

        elif tool_name == "notify_class":
            cn = args.get("class_name", "")
            msg = args.get("message", "")
            if args.get("type") == "late":
                m = re.search(r'(\d+)', msg)
                return set_running_late(db, user, cn, int(m.group(1)) if m else 5)
            return send_announcement(db, user, cn, msg)

        elif tool_name == "ring_bell":
            if user.role.rank < Role.ACADEMIC_MASTER.rank:
                return {"success": False, "reason": "Only Academic Master or higher can ring the bell."}
            return _ring_bell_manual(db, user, args.get("pattern", "single").upper())

        elif tool_name == "manage_request":
            action = args.get("action", "").lower()
            if action == "request": return request_substitute(db, user, args.get("class_name",""), period_number=args.get("period"), reason=args.get("reason"))
            elif action == "approve": return approve_request(db, user, args.get("request_id",""))
            elif action in ("pending","list"): return get_pending_requests(db)
            return {"error": f"Unknown action: {action}"}

        elif tool_name == "assign_teacher":
            return assign_teacher_to_class(db, user, args.get("teacher_name",""), args.get("subject",""), args.get("class_name",""))

        elif tool_name == "school_event":
            et = args.get("event_type","").lower()
            td = None
            if args.get("date"):
                try: td = date.fromisoformat(args["date"])
                except: pass
            if et == "cancel_day":
                cn = args.get("class_name", "")
                if cn.lower() in ("all", "school", "whole school", "everyone", ""):
                    # Cancel ALL classes for the day
                    return _cancel_school_day(db, user, td, args.get("reason"))
                return cancel_class_day(db, user, cn, td, args.get("reason"))
            if et == "modify_bell":
                slot_label = args.get("class_name", "")
                minutes = args.get("minutes", 10)
                weekday = td.weekday() if td else None
                return modify_bell_time(db, user, slot_label, minutes, weekday, args.get("reason"))
            if et == "cancel_assembly":
                # Cancel assembly = set its duration to 0 and shift everything earlier
                weekday = td.weekday() if td else None
                return modify_bell_time(db, user, "Assembly", 0, weekday, args.get("reason") or "Assembly cancelled")
            if et in ("holiday","early_closure","assembly_insert"):
                if user.role.rank < Role.HEAD_MASTER.rank:
                    return {"success":False,"reason":"Only Head Master can declare school-wide events."}
                return _create_school_event(db, user, et, args.get("class_name"), td, args.get("reason"))
            return {"error": f"Unknown event: {et}. Available: cancel_day, modify_bell, cancel_assembly, holiday, early_closure"}

        return {"error": f"Unknown tool: {tool_name}"}
    except Exception as e:
        return {"error": f"Error: {str(e)}"}


# ════════════════════════════════════════════════════════════════
#  QUERY-TOOL HANDLERS (Task 3.1) — thin (db, user, args) -> dict wrappers
# ════════════════════════════════════════════════════════════════
#
# Read-only handlers for the 9 query tools. Each wires a catalogue tool onto the
# corresponding `timetable_ops` read function. They run immediately — no
# confirmation, no commit, no push. All timetable reads flow through
# `timetable_ops`, which sources live state from `ActiveWeekTimetable` (R9.1).
# Behaviour is extracted verbatim from `_legacy_execute_tool` so the only change
# is the new tool names and the `scope` enum (the legacy `week` boolean maps to
# `scope == "week"`). Registered at module load via `register_handler` below so
# `execute_tool` dispatches to them.


def _h_lookup_timetable(db: Session, user: User, args: dict) -> dict:
    """Class/teacher/own timetable for a named day or the whole week (R5.1, R8.1, R8.3, R9.1).

    ``week='next'`` reads next week's plannable tables (work item I): a next-week
    target date resolves to a ``week_start`` of next Monday, so the timetable_ops
    reads fall through to the NextWeek* tables automatically.
    """
    who = (args.get("who") or "").strip()
    day_str = args.get("day", "today")
    week = args.get("scope") == "week"
    next_week = (args.get("week") or "this").lower() == "next"
    subject_q = (args.get("subject") or "").strip()
    period_arg = args.get("period")
    try:
        period_arg = int(period_arg) if period_arg not in (None, "") else None
    except (TypeError, ValueError):
        period_arg = None

    # An explicit calendar date (YYYY-MM-DD) overrides day/week entirely.
    explicit_date = None
    if args.get("date"):
        try:
            explicit_date = date.fromisoformat(str(args["date"]).strip())
        except ValueError:
            explicit_date = None

    # Resolve a named day to a weekday; "today" (or unknown) → today's weekday,
    # which is None on weekends so we can ask the user which weekday they mean.
    weekday = _day_to_weekday(day_str)
    if weekday is None:
        wd = date.today().weekday()
        weekday = wd if wd <= 4 else None
    # Anchor the weekday to THIS (or NEXT) week's Monday. This fixes the previous
    # double-advance where a mid-week named day rolled forward AND the next-week
    # +7 pushed it a whole week past the generated next-week tables (empty read).
    if explicit_date is not None:
        target_date = explicit_date
    else:
        target_date = _week_anchored_date(weekday, next_week)

    # The target day must be inside the live window. Reads may VIEW a past
    # this-week day (its periods show as 'Ended'); only writes block the past.
    if target_date is not None:
        _ok, _msg = is_day_reachable(target_date, today=date.today(), allow_past=True)
        if not _ok:
            return {"message": _msg}

    if _is_class_name(who):
        if week:
            # Whole-week scope returns the full week; focused subject/period
            # filtering on a week is future work (needs a week-aware renderer).
            return get_weekly_timetable(db, who)
        if target_date is None:
            return {"message": "Today is a weekend. Which day would you like? (Monday-Friday)"}
        data = get_class_timetable(db, who, target_date)
        if not data or (len(data) == 1 and data[0].get("error")):
            return {"message": (data[0]["error"] if data and data[0].get("error") else "No timetable found.")}
        # Focused question → return only the matching period(s)/subject so the
        # answer is precise (not a whole-day dump). No match → a plain message
        # the model relays as a clear "No".
        if subject_q or period_arg is not None:
            matched = _filter_class_timetable(data, subject_q, period_arg)
            if matched:
                return {"timetable": matched, "subject_query": subject_q}
            what = subject_q or (f"period {period_arg}" if period_arg is not None else "that")
            return {"message": f"There is no {what} period for {who} on that day."}
        return {"timetable": data}

    # Teacher / "me" lookups
    if who.lower() in ("me", "my", "mine", "my schedule"):
        if week:
            weekly = {}
            for wd in range(5):
                d = _week_anchored_date(wd, next_week)
                s = get_teacher_schedule(db, user, d)
                if s:
                    weekly[["Mon", "Tue", "Wed", "Thu", "Fri"][wd]] = s
            return {"teacher": user.display_name, "weekly": weekly}
        if target_date is None:
            return {"message": "Today is a weekend. Which day would you like?"}
        data = get_teacher_schedule(db, user, target_date)
        return {"schedule": data} if data else {"message": "No periods for this day."}

    return get_teacher_info(db, who, target_date)


def _h_lookup_person(db: Session, user: User, args: dict) -> dict:
    """Staff profile + contact details (R5.2)."""
    return get_user_details(db, args.get("name", ""))


def _h_lookup_subject(db: Session, user: User, args: dict) -> dict:
    """Who teaches a subject and where (R5.3). With class_name, restrict to that
    class. If the model mistakes a CLASS for the subject (e.g. asks for a class's
    subjects via this tool), route to that class's subject list instead."""
    subject = (args.get("subject") or "").strip()
    cls = args.get("class_name") or args.get("class")
    if cls:
        return find_teacher_for_subject(db, subject, cls)
    if _is_class_name(subject):
        # "what subjects does Form 1A take" mis-routed here → answer it correctly.
        return get_class_subjects(db, subject)
    return get_subject_info(db, subject)


def _h_school_status(db: Session, user: User, args: dict) -> dict:
    """Live school status; with class_name, what that class is doing now (R5.4).
    With at_time (HH:MM), what is happening at that specific clock time (A2)."""
    cls = (args.get("class_name") or args.get("who") or "").strip()
    at_time = (args.get("at_time") or "").strip()
    if at_time:
        return get_period_at_time(db, at_time, class_name=cls if cls and _is_class_name(cls) else None)
    if cls and _is_class_name(cls):
        return get_class_current_period(db, cls)
    status = get_today_status(db)
    status["current_period_detail"] = get_current_period(db)
    return status


def _h_bell_schedule(db: Session, user: User, args: dict) -> dict:
    """Daily bell timing (R5.5), with optional day/next-week selection."""
    next_week = (args.get("week") or "this").lower() == "next"
    weekday = _day_to_weekday(args.get("day", "today"))
    if weekday is None:
        wd = date.today().weekday()
        weekday = wd if wd <= 4 else 0
    today = date.today()
    monday = today - timedelta(days=today.weekday())
    if next_week:
        monday += timedelta(days=7)
    return get_bell_schedule(db, weekday=weekday, week_start=monday)


def _h_list_staff(db: Session, user: User, args: dict) -> dict:
    """Staff directory with roles + workload (R5.6)."""
    return get_staff_directory(db, args.get("role_filter"))


def _h_search_info(db: Session, user: User, args: dict) -> dict:
    """General school info — classes/subjects/overview/admins (R5.7). With
    class_name, list the subjects (and teachers) that class takes."""
    cls = args.get("class_name") or args.get("class")
    if cls:
        return get_class_subjects(db, cls)
    return search_school_info(db, args.get("query", "overview"))


def _h_check_availability(db: Session, user: User, args: dict) -> dict:
    """Report who/what is free at a period/day — read only (R5.8)."""
    period_num = args.get("period", 1)
    weekday = _day_to_weekday(args.get("day", "today"))
    if weekday is None:
        weekday = date.today().weekday()
        if weekday > 4:
            weekday = 0  # Default a weekend "today" to Monday (legacy behaviour).
    room = args.get("room")
    if room:
        return get_room_availability(db, room, period_num, weekday)
    return get_available_teachers(db, period_num, weekday)


def _h_get_history(db: Session, user: User, args: dict) -> dict:
    """Recent command-log records (R5.9)."""
    return get_command_history(db, args.get("user"), args.get("limit", 10))


def _h_list_changes(db: Session, user: User, args: dict) -> dict:
    """Schedule changes/events for a week or day, optionally per class."""
    next_week = (args.get("week") or "this").lower() == "next"
    weekday = _day_to_weekday(args.get("day")) if args.get("day") else None
    today = date.today()
    monday = today - timedelta(days=today.weekday())
    if next_week:
        monday += timedelta(days=7)
    return get_schedule_changes(db, week_start=monday, weekday=weekday, class_name=args.get("class_name"))


# Register all 9 query handlers so `execute_tool` dispatches to them.
register_handler("lookup_timetable", _h_lookup_timetable)
register_handler("lookup_person", _h_lookup_person)
register_handler("lookup_subject", _h_lookup_subject)
register_handler("school_status", _h_school_status)
register_handler("bell_schedule", _h_bell_schedule)
register_handler("list_staff", _h_list_staff)
register_handler("search_info", _h_search_info)
register_handler("check_availability", _h_check_availability)
register_handler("get_history", _h_get_history)
register_handler("list_changes", _h_list_changes)


# ════════════════════════════════════════════════════════════════
#  WRITE-TOOL HANDLERS — modify_period (Task 4.1)
# ════════════════════════════════════════════════════════════════
#
# `modify_period` is structured as a **two-phase** write tool so the SAME logic
# backs Phase 1 (preview) and Phase 2 (commit). It is registered via
#   register_handler("modify_period", <preview>, commit=<commit>)
# so the *handler* slot holds the preview callable (the Phase-1 default that
# `execute_tool` dispatches to today) and the *commit* slot holds the DB-writing
# callable (used by `confirm_action` in task 4.10). Both share the signature
# (db, user, args) -> dict.
#
# How "validate in preview, write in commit" avoids double-applying
# -----------------------------------------------------------------
# The existing `timetable_ops` write functions (postpone_period / cancel_period
# / swap_periods) validate AND commit together: each first calls
# `validate_teacher_action(...)` (a pure, read-only RBAC + scheduling check that
# performs NO writes and NO commit) and only then mutates `ActiveWeekTimetable`
# and adds a `ScheduleOverride`.
#
#   * PREVIEW calls `validate_teacher_action(...)` DIRECTLY — exactly the same
#     read-only check the write functions use internally — to confirm RBAC /
#     conflicts and to build the human-readable summary. It never calls the
#     timetable_ops write functions, so it writes NOTHING to the DB.
#   * COMMIT calls the timetable_ops write functions, which re-run the same
#     read-only validation and then perform the single DB write.
#
# Validation therefore runs at most twice (once for the preview summary, once
# inside the commit), but the *mutation* happens exactly once (only in commit),
# so there is no double-application of the change. This is the clean split the
# design's "Thrust 1.B.2 — Two-phase preview/confirm" requires.
#
# Preview return shape (so task 4.9 can build the needs_confirmation envelope)
# ----------------------------------------------------------------------------
#   * Valid preview  -> {"success": True, "preview": True, "summary": <str>,
#                        "tool": "modify_period"}
#   * RBAC/conflict rejection (validate_teacher_action failed)
#                    -> {"success": False, "reason": <str>}   (flows back per R7.x)
#   * Missing conditional-required param
#                    -> {"error": "missing_parameter", "missing": [...], ...} (R2.7)
#   * Weekend "today" guard
#                    -> {"success": False, "reason": "...specify a weekday..."} (R8.2)
# Task 4.9 wraps the valid-preview dict into the
# {"status":"needs_confirmation","pending_id":...,"action_summary": summary,...}
# envelope and stores a PendingAction; the rejection / error shapes are returned
# to the user as-is (and must NOT create a PendingAction).


def _on_day_suffix(target_date: date | None) -> str:
    """Human-readable ' on <Weekday>' suffix, empty when the date is today/unset."""
    if target_date is None:
        return ""
    return f" on {target_date.strftime('%A')}"


def _is_next_week_target(target_date: date | None) -> bool:
    """True if ``target_date`` falls in a week after the current (live) week.

    Used for scope-correct pushes (work item J): a next-week change must commit
    to the next-week tables WITHOUT refreshing any live display, since next week
    is not on screen yet.
    """
    if target_date is None:
        return False
    today = date.today()
    this_monday = today - timedelta(days=today.weekday())
    target_monday = target_date - timedelta(days=target_date.weekday())
    return target_monday > this_monday


def _parse_iso_date(args: dict) -> date | None:
    """Parse an explicit YYYY-MM-DD ``date`` argument, or None if absent/invalid."""
    s = args.get("date")
    if not s:
        return None
    try:
        return date.fromisoformat(str(s).strip())
    except (ValueError, TypeError):
        return None


def _live_date_range() -> tuple[date, date]:
    """The window covered by the live tables: this week's Monday → next week's Friday."""
    today = date.today()
    this_monday = today - timedelta(days=today.weekday())
    next_friday = this_monday + timedelta(days=11)
    return this_monday, next_friday


def _date_out_of_range_msg(d: date | None) -> str | None:
    """Friendly message if a date is outside the this-week/next-week live window."""
    if d is None:
        return None
    lo, hi = _live_date_range()
    if d < lo or d > hi:
        return (
            f"I can only see this week and next week "
            f"({lo.strftime('%a %d %b')} – {hi.strftime('%a %d %b')}). "
            f"{d.strftime('%a %d %b %Y')} is outside that window, so I can't change it yet."
        )
    return None


def _period_label(db: Session, v) -> str:
    """'Period N (Subject)' for a validated period, or 'Period N' if unknown (UX:
    show the subject alongside the period in every preview/confirmation)."""
    te = getattr(v, "timetable_entry", None)
    n = te.period_number if te else None
    subj = ""
    try:
        from app.models.db_models import Subject
        sid = te.subject_id if te else None
        if sid:
            s = db.get(Subject, sid)
            subj = s.name if s else ""
    except Exception:
        subj = ""
    return f"Period {n} ({subj})" if subj else f"Period {n}"


def _modify_period_resolve(args: dict) -> tuple[dict | None, dict | None]:
    """Shared preview/commit resolution: weekend guard + conditional-required + day.

    Returns ``(error, None)`` if the call must stop early (weekend guard or a
    missing conditional-required parameter), else ``(None, resolved)`` where
    ``resolved`` is a normalized dict of the parameters both phases need. This
    runs in BOTH phases so the preview and the commit agree on exactly what
    would change / is changing.
    """
    action = (args.get("action") or "").lower()
    day_str = args.get("day")
    explicit_date = _parse_iso_date(args)

    # ── Explicit calendar date overrides day/week entirely (A1) ──
    # If the user named a date (YYYY-MM-DD), it must be honored for writes too —
    # and guarded against the live window (past is closed, only this/next week).
    if explicit_date is not None:
        ok, msg = is_day_reachable(explicit_date, today=date.today())
        if not ok:
            return ({"success": False, "reason": msg}, None)

    # ── Weekend guard (R8.2) ────────────────────────────────────
    # If today is Sat/Sun and the user did not name a weekday OR an explicit
    # date, refuse and change nothing — ask for an explicit weekday.
    if (
        explicit_date is None
        and date.today().weekday() > 4
        and (not day_str or day_str == "today")
    ):
        return (
            {
                "success": False,
                "reason": (
                    "Today is a weekend. Please specify which weekday "
                    "(Monday–Friday) you want to modify."
                ),
            },
            None,
        )

    # ── Conditional-required params (R2.7) ──────────────────────
    # postpone needs `minutes`; swap needs `swap_with`. (action/class_name are
    # already enforced by execute_tool from the catalogue `required` list.)
    missing: list[str] = []
    if action in ("postpone", "extend", "shorten") and args.get("minutes") in (None, ""):
        missing.append("minutes")
    if action == "swap" and args.get("swap_with") in (None, ""):
        missing.append("swap_with")
    if missing:
        return (
            {
                "error": "missing_parameter",
                "tool": "modify_period",
                "missing": missing,
                "message": f"Missing required parameter(s): {', '.join(missing)}.",
            },
            None,
        )

    # ── Resolve the target date from the named day ──────────────
    # An explicit calendar date (A1) wins; else `day` unspecified/"today" on a
    # WEEKDAY -> None -> timetable_ops defaults to today, and a named weekday
    # resolves to that weekday's date (this week, shifted +7 for next week).
    if explicit_date is not None:
        target_date = explicit_date
    else:
        weekday = _day_to_weekday(day_str) if day_str else None
        target_date = _weekday_to_date(weekday)

        # ── Next-week routing (work item I) ─────────────────────
        if (args.get("week") or "this").lower() == "next":
            if target_date is None:
                base = _weekday_to_date(date.today().weekday())
                target_date = (base or date.today()) + timedelta(days=7)
            else:
                target_date = target_date + timedelta(days=7)

    # Final guard: the resolved date must be inside the live window (past/closed
    # days and beyond-next-week are refused) — for named days too, not just dates.
    if target_date is not None:
        ok, msg = is_day_reachable(target_date, today=date.today())
        if not ok:
            return ({"success": False, "reason": msg}, None)

    resolved = {
        "action": action,
        "class_name": args.get("class_name", ""),
        "subject": args.get("subject"),
        "period": args.get("period"),
        "minutes": args.get("minutes"),
        "swap_with": args.get("swap_with"),
        "reason": args.get("reason"),
        "target_date": target_date,
    }
    return (None, resolved)


def _to_int(v) -> int | None:
    try:
        return int(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _resolve_cancel_dates(args: dict) -> list[date]:
    """Resolve which calendar dates a (possibly batch) cancel spans.

    * an explicit weekday (not "today")      -> that single date (shifted +7 if week="next")
    * no day + week="next"                    -> all 5 weekdays of NEXT week
    * no day + explicit week="this"           -> all 5 weekdays of THIS week
    * "today" / nothing                       -> today only
    Weekend "today" yields [] so callers ask for a weekday.
    """
    raw_day = args.get("day")
    raw_week = args.get("week")
    explicit_date = _parse_iso_date(args)
    if explicit_date is not None:
        return [explicit_date]
    if raw_day and raw_day != "today":
        wd = _day_to_weekday(raw_day)
        d = _weekday_to_date(wd)
        if d is not None and (raw_week or "").lower() == "next":
            d = d + timedelta(days=7)
        return [d] if d is not None else []
    # No specific weekday named.
    if (raw_week or "").lower() in ("this", "next"):
        today = date.today()
        monday = today - timedelta(days=today.weekday())
        if raw_week.lower() == "next":
            monday = monday + timedelta(days=7)
        return [monday + timedelta(days=i) for i in range(5)]
    # "today" or unspecified → today only (skip weekends).
    today = date.today()
    return [today] if today.weekday() <= 4 else []


# Period actions that support BULK/scoped application (period omitted). swap is
# excluded — it is inherently a pairwise operation needing two explicit periods.
_BATCH_ACTIONS = {"cancel", "postpone", "extend", "shorten", "self_study"}


def _bulk_modify_summary(action: str, minutes: int | None, targets: list[dict]) -> str:
    """Build a concise, findings-style preview summary for a batch period change."""
    n = len(targets)
    shown = targets[:8]
    parts = [
        f"{t['class_name']} P{t['period']} ({t['subject']}, {t['weekday']} {t['start']})"
        for t in shown
    ]
    more = f" …and {n - 8} more" if n > 8 else ""
    noun = "period" if n == 1 else "periods"
    lead = {
        "cancel": f"Cancel {n} {noun}",
        "postpone": f"Postpone {n} {noun} by {minutes} minutes",
        "extend": f"Extend {n} {noun} by {minutes} minutes",
        "shorten": f"Shorten {n} {noun} by {minutes} minutes",
        "self_study": f"Set {n} {noun} to self-study",
    }.get(action, f"Update {n} {noun}")
    return f"{lead}: " + "; ".join(parts) + more + "."


def _bulk_modify_preview(db: Session, user: User, args: dict) -> dict:
    """PREVIEW for a multi-period change (period omitted): enumerate + summarize."""
    action = (args.get("action") or "").lower()
    minutes = _to_int(args.get("minutes"))
    if action in ("postpone", "extend", "shorten") and minutes is None:
        return {
            "error": "missing_parameter", "tool": "modify_period", "missing": ["minutes"],
            "message": "Missing required parameter(s): minutes.",
        }
    dates = _resolve_cancel_dates(args)
    # Drop past/out-of-window dates (closed days are not modifiable).
    reachable = [d for d in dates if is_day_reachable(d, today=date.today())[0]]
    if dates and not reachable:
        _ok, _msg = is_day_reachable(dates[0], today=date.today())
        return {"success": False, "reason": _msg or "That day is outside the window I can change."}
    dates = reachable
    if not dates:
        return {
            "success": False,
            "reason": "Today is a weekend — please tell me which weekday (Monday–Friday) to change.",
        }
    # Explicit date must be inside the live window.
    _ed = _parse_iso_date(args)
    if _ed is not None:
        _ok, _msg = is_day_reachable(_ed, today=date.today())
        if not _ok:
            return {"success": False, "reason": _msg}
    targets = enumerate_cancelable_periods(
        db, user,
        class_name=args.get("class_name", ""),
        subject_code=args.get("subject"),
        after_period=_to_int(args.get("after_period")),
        dates=dates,
    )
    if not targets:
        return {"success": False, "reason": "I couldn't find any matching periods for that request."}
    return {
        "success": True, "preview": True,
        "summary": _bulk_modify_summary(action, minutes, targets), "tool": "modify_period",
    }


def _bulk_modify_commit(db: Session, user: User, args: dict) -> dict:
    """COMMIT for a multi-period change: apply each resolved target, push per class."""
    action = (args.get("action") or "").lower()
    minutes = _to_int(args.get("minutes"))
    dates = [d for d in _resolve_cancel_dates(args) if is_day_reachable(d, today=date.today())[0]]
    targets = enumerate_cancelable_periods(
        db, user,
        class_name=args.get("class_name", ""),
        subject_code=args.get("subject"),
        after_period=_to_int(args.get("after_period")),
        dates=dates,
    )
    if not targets:
        return {"success": False, "reason": "No matching periods found to update."}

    reason = args.get("reason")
    applied = 0
    failed = 0
    current_week_classes: set[str] = set()
    for t in targets:
        cn, p, d = t["class_name"], t["period"], t["date"]
        if action == "cancel":
            res = cancel_period(db, user, cn, None, p, target_date=d, reason=reason)
        elif action == "postpone":
            res = postpone_period(db, user, cn, None, p, minutes, target_date=d, reason=reason)
        elif action == "extend":
            res = extend_period(db, user, cn, None, p, minutes, target_date=d, reason=reason)
        elif action == "shorten":
            res = shorten_period(db, user, cn, None, p, minutes, target_date=d, reason=reason)
        elif action == "self_study":
            res = set_self_study(db, user, cn, None, p, target_date=d, reason=reason)
        else:
            res = {"success": False}
        if res.get("success") is True:
            applied += 1
            if not _is_next_week_target(d):
                current_week_classes.add(cn)
        else:
            failed += 1

    # Scope-correct push (R11): per current-week class; one all-displays push when many.
    if len(current_week_classes) >= 4:
        notifier.push_all_update()
    else:
        for cn in current_week_classes:
            notifier.push_class_update(cn)

    if applied == 0:
        return {"success": False, "reason": "None of the matching periods could be updated."}
    verb = {
        "cancel": "Cancelled", "postpone": "Postponed", "extend": "Extended",
        "shorten": "Shortened", "self_study": "Set to self-study",
    }.get(action, "Updated")
    msg = f"{verb} {applied} period(s)."
    if failed:
        msg += f" {failed} could not be updated (already changed or not permitted)."
    return {"success": True, "message": msg, "applied": applied, "failed": failed}


def _h_modify_period_preview(db: Session, user: User, args: dict) -> dict:
    """PREVIEW (Phase 1): validate + summarize, commit NOTHING (R6.7, R8.2, R2.7).

    Resolves the weekend guard and conditional-required params, runs the
    read-only `validate_teacher_action` RBAC/scheduling check, and builds a
    human-readable summary of what WOULD change. Writes nothing to the DB.
    """
    # Batch period change: a batch-capable action with NO single period → multi-
    # period scope ("postpone all my Form 2B periods today", "self-study all my
    # Physics periods next week", "cancel everything after period 3", admin
    # "cancel all of Monday's events"). swap is excluded (needs two periods).
    if (args.get("action") or "").lower() in _BATCH_ACTIONS and args.get("period") in (None, ""):
        return _bulk_modify_preview(db, user, args)

    err, r = _modify_period_resolve(args)
    if err is not None:
        return err

    action = r["action"]
    cn = r["class_name"]
    td = r["target_date"]

    if action == "postpone":
        v = validate_teacher_action(
            db, user, EventType.POSTPONE, class_name=cn, subject_code=r["subject"],
            period_number=r["period"], target_date=td, delta_minutes=r["minutes"],
        )
        if not v.ok:
            return {"success": False, "reason": v.reason}  # R7.1/7.2/7.3 flow back
        summary = (
            f"Postpone {_period_label(db, v)} for "
            f"{v.school_class.name} by {r['minutes']} minutes{_on_day_suffix(td)}."
        )
    elif action == "cancel":
        v = validate_teacher_action(
            db, user, EventType.CANCEL, class_name=cn, subject_code=r["subject"],
            period_number=r["period"], target_date=td,
        )
        if not v.ok:
            return {"success": False, "reason": v.reason}
        summary = (
            f"Cancel {_period_label(db, v)} for "
            f"{v.school_class.name}{_on_day_suffix(td)}."
        )
    elif action == "swap":
        period_a = r["period"] or 1
        period_b = r["swap_with"]
        v = validate_teacher_action(
            db, user, EventType.SWAP, class_name=cn, period_number=period_a, target_date=td,
        )
        if not v.ok:
            return {"success": False, "reason": v.reason}
        v2 = validate_teacher_action(
            db, user, EventType.SWAP, class_name=cn, period_number=period_b, target_date=td,
        )
        if not v2.ok:
            return {"success": False, "reason": v2.reason}
        summary = (
            f"Swap {_period_label(db, v)} with {_period_label(db, v2)} for "
            f"{v.school_class.name}{_on_day_suffix(td)}."
        )
    elif action in ("extend", "shorten"):
        ev = EventType.EXTEND if action == "extend" else EventType.SHORTEN
        v = validate_teacher_action(
            db, user, ev, class_name=cn, subject_code=r["subject"],
            period_number=r["period"], target_date=td, delta_minutes=r["minutes"],
        )
        if not v.ok:
            return {"success": False, "reason": v.reason}
        summary = (
            f"{action.title()} {_period_label(db, v)} for "
            f"{v.school_class.name} by {r['minutes']} minutes{_on_day_suffix(td)}."
        )
    elif action == "self_study":
        v = validate_teacher_action(
            db, user, EventType.SELF_STUDY, class_name=cn, subject_code=r["subject"],
            period_number=r["period"], target_date=td,
        )
        if not v.ok:
            return {"success": False, "reason": v.reason}
        summary = (
            f"Set {_period_label(db, v)} for "
            f"{v.school_class.name} to self-study{_on_day_suffix(td)}."
        )
    else:
        return {
            "error": "unknown_action",
            "tool": "modify_period",
            "message": f"Unknown action '{action}'. Use postpone, cancel, swap, extend, shorten, or self_study.",
        }

    # Valid, uncommitted preview. Task 4.9 adapts this into the
    # needs_confirmation/pending_id envelope and stores a PendingAction.
    return {"success": True, "preview": True, "summary": summary, "tool": "modify_period"}


def _h_modify_period_commit(db: Session, user: User, args: dict) -> dict:
    """COMMIT (Phase 2): perform the real DB write via timetable_ops (R6.9, R9.2, R9.4).

    Dispatches the resolved action to postpone_period / cancel_period /
    swap_periods and returns their result dict UNCHANGED so RBAC
    {"success": False, "reason": ...} rejections flow straight back (R7.1–7.3)
    and a success persists to ActiveWeekTimetable + ScheduleOverride.
    """
    # Batch period change commit (mirrors the preview branch above).
    if (args.get("action") or "").lower() in _BATCH_ACTIONS and args.get("period") in (None, ""):
        return _bulk_modify_commit(db, user, args)

    err, r = _modify_period_resolve(args)
    if err is not None:
        return err

    action = r["action"]
    cn = r["class_name"]
    td = r["target_date"]

    if action == "postpone":
        result = postpone_period(
            db, user, cn, r["subject"], r["period"], r["minutes"],
            target_date=td, reason=r["reason"],
        )
    elif action == "cancel":
        result = cancel_period(
            db, user, cn, r["subject"], r["period"], target_date=td, reason=r["reason"],
        )
    elif action == "swap":
        result = swap_periods(db, user, cn, r["period"] or 1, r["swap_with"], target_date=td)
    elif action == "extend":
        result = extend_period(db, user, cn, r["subject"], r["period"], r["minutes"],
                               target_date=td, reason=r["reason"])
    elif action == "shorten":
        result = shorten_period(db, user, cn, r["subject"], r["period"], r["minutes"],
                                target_date=td, reason=r["reason"])
    elif action == "self_study":
        result = set_self_study(db, user, cn, r["subject"], r["period"],
                                target_date=td, reason=r["reason"])
    else:
        return {
            "error": "unknown_action",
            "tool": "modify_period",
            "message": f"Unknown action '{action}'. Use postpone, cancel, swap, extend, shorten, or self_study.",
        }

    # Push-on-success only (R11.1): a successful postpone/cancel/swap refreshes
    # the affected class's display. A falsy result (RBAC/scheduling rejection)
    # never pushes (R11.5); previews never reach this commit path (R11.6).
    # Scope-correct (work item J): a NEXT-week change is not on any live display
    # yet, so it commits to the next-week table WITHOUT a live push; only a
    # current-week change refreshes the class display.
    # Module-attribute call style (`notifier.push_class_update`) keeps tests'
    # monkeypatches effective. Fire-and-forget: never awaited, never raises.
    if result.get("success") is True and not _is_next_week_target(td):
        notifier.push_class_update(cn)
    return result


# Register modify_period: preview is the Phase-1 handler, commit is the Phase-2
# callable used by confirm_action (task 4.10).
register_handler("modify_period", _h_modify_period_preview, commit=_h_modify_period_commit)


# ════════════════════════════════════════════════════════════════
#  WRITE-TOOL HANDLERS — remaining write tools (Task 4.5)
# ════════════════════════════════════════════════════════════════
#
# The four remaining write tools (notify_class, ring_bell, manage_request,
# assign_teacher, school_event) follow the SAME two-phase shape established for
# modify_period in task 4.1:
#
#   register_handler(name, <preview>, commit=<commit>)
#
# where the *handler* slot holds the Phase-1 PREVIEW callable (validate + build a
# human-readable summary, write NOTHING) and the *commit* slot holds the Phase-2
# COMMIT callable (perform the real DB write via timetable_ops and return its
# result UNCHANGED). Both share the (db, user, args) -> dict signature.
#
# Preview return shape — identical to 4.1, so task 4.9 can wrap every write tool
# uniformly into the needs_confirmation/pending_id envelope:
#   * Valid preview  -> {"success": True, "preview": True, "summary": <str>, "tool": <name>}
#   * Rejection      -> {"success": False, "reason": <str>}
#   * Missing param  -> {"error": "missing_parameter", "missing": [...], ...}
#
# Where a tool's underlying timetable_ops function performs its OWN validation
# (RBAC + scheduling) and commit together, the preview re-uses the read-only
# parts of that validation (e.g. `validate_teacher_action`, a fuzzy class
# lookup, or a rank comparison) so it can reject early and write nothing, while
# the authoritative validation still runs again inside the commit's
# timetable_ops call. A few tools have NO read-only validation hook of their own
# (`ring_bell`, `assign_teacher`) — for those the preview is necessarily lighter
# (it does the rank/feasibility checks it CAN and builds the summary); the
# binding validation runs in commit. Each such tool is documented inline below.


# ---- notify_class — announcement | running-late (R6.2, R6.9) ----------------
#
# notify_class is the SOLE owner of running-late. type=announcement persists a
# CLASS_ANNOUNCEMENT override; type=late records the late shift via
# `set_running_late` (which runs `validate_teacher_action` and persists a
# RUNNING_LATE override) — both write to the schedule-override history on commit
# (R6.9). For type=late we parse the minutes out of the message (first integer,
# default 5), mirroring the legacy behaviour.


def _notify_class_minutes(message: str) -> int:
    """Parse the running-late minutes from the message — first integer, default 5."""
    m = re.search(r"(\d+)", message or "")
    return int(m.group(1)) if m else 5


def _h_notify_class_preview(db: Session, user: User, args: dict) -> dict:
    """PREVIEW: validate + summarize, write NOTHING (R6.2)."""
    from sqlalchemy import select
    from app.models.db_models import SchoolClass

    cn = (args.get("class_name") or "").strip()
    msg = args.get("message") or ""
    kind = (args.get("type") or "announcement").lower()

    # School-wide announcement: class_name = all/school/everyone.
    if kind != "late" and cn and cn.lower() in _WHOLE_SCHOOL:
        return {"success": True, "preview": True,
                "summary": f"Announce to ALL classes: {msg}", "tool": "notify_class"}

    if kind == "late":
        # Same read-only RBAC/scheduling check set_running_late runs internally.
        minutes = _notify_class_minutes(msg)
        v = validate_teacher_action(db, user, EventType.RUNNING_LATE, class_name=cn)
        if not v.ok:
            return {"success": False, "reason": v.reason}
        summary = (
            f"Notify {v.school_class.name} you are running {minutes} minutes late."
        )
    else:
        # Announcement has no RBAC; validate only that the class exists (read-only).
        school_class = db.scalar(
            select(SchoolClass).where(SchoolClass.name.ilike(f"%{cn}%"))
        )
        if not school_class:
            return {"success": False, "reason": f"No class found matching '{cn}'."}
        summary = f"Announce to {school_class.name}: {msg}"

    return {"success": True, "preview": True, "summary": summary, "tool": "notify_class"}


def _h_notify_class_commit(db: Session, user: User, args: dict) -> dict:
    """COMMIT: perform the real DB write via timetable_ops, result unchanged (R6.2, R6.9).

    On success, push the announcement / running-late message to the class
    display so the screen shows it (R11.2). Push-on-success only: a rejected
    notification (no matching class / RBAC) never pushes (R11.5), and previews
    never reach this path (R11.6). Fire-and-forget via the module attribute.
    """
    cn = (args.get("class_name") or "").strip()
    msg = args.get("message") or ""
    kind = (args.get("type") or "announcement").lower()

    # School-wide announcement: record a BROADCAST + push to every display.
    if kind != "late" and cn and cn.lower() in _WHOLE_SCHOOL:
        result = broadcast_announcement(db, user, msg)
        if result.get("success") is True:
            notifier.push_all_notification(msg)
        return result

    if kind == "late":
        result = set_running_late(db, user, cn, _notify_class_minutes(msg))
    else:
        result = send_announcement(db, user, cn, msg)

    if result.get("success") is True:
        # For type=late we push the late message text so the display shows it.
        notifier.push_class_notification(cn, msg)
    return result


register_handler("notify_class", _h_notify_class_preview, commit=_h_notify_class_commit)


# ---- ring_bell — manual bell ring (R6.3) ------------------------------------
#
# RBAC: only Academic Master or higher may ring the bell. `_ring_bell_manual`
# has NO internal rank check (the legacy executor gated it before calling), so
# the rank check IS the authoritative validation and must run in BOTH phases.
# The preview is otherwise light by nature — there is nothing to commit-validate
# beyond the rank and the pattern — so it does the rank check and builds the
# summary; commit re-checks rank then rings. The pattern is canonicalised to the
# uppercase `BellPattern` vocabulary.


def _ring_bell_pattern(args: dict) -> str:
    """Canonical uppercase bell pattern (defaults to SINGLE), from the BellPattern enum."""
    from app.models.enums import BellPattern

    raw = (args.get("pattern") or "SINGLE").upper()
    return raw if raw in BellPattern.__members__ else "SINGLE"


def _h_ring_bell_preview(db: Session, user: User, args: dict) -> dict:
    """PREVIEW: rank check + summary, write NOTHING (R6.3).

    Necessarily light: `_ring_bell_manual` exposes no read-only validation hook,
    so the rank check here is the authoritative gate (re-run in commit).
    """
    if user.role.rank < Role.ACADEMIC_MASTER.rank:
        return {"success": False, "reason": "Only Academic Master or higher can ring the bell."}
    pattern = _ring_bell_pattern(args)
    return {
        "success": True,
        "preview": True,
        "summary": f"Ring the school bell ({pattern}).",
        "tool": "ring_bell",
    }


def _h_ring_bell_commit(db: Session, user: User, args: dict) -> dict:
    """COMMIT: re-check rank (authoritative) then ring via _ring_bell_manual (R6.3).

    On success, push the canonical bell pattern to the bell monitors so the
    manual ring reaches the software bell in real time (R13.2). The pattern is
    already validated/uppercased by `_ring_bell_pattern` (a BellPattern member,
    default SINGLE — R13.4). A rejected ring (rank gate or manual failure) pushes
    nothing (R13.2). This call is independent of the scheduled-ring push, so a
    simultaneous scheduled + manual trigger produces two ring events (R13.3).
    Module-attribute call style keeps tests' monkeypatches effective; the push is
    fire-and-forget (never awaited, never raises).
    """
    if user.role.rank < Role.ACADEMIC_MASTER.rank:
        return {"success": False, "reason": "Only Academic Master or higher can ring the bell."}
    pattern = _ring_bell_pattern(args)
    result = _ring_bell_manual(db, user, pattern)
    if result.get("success") is True:
        notifier.push_bell_ring(pattern)
    return result


register_handler("ring_bell", _h_ring_bell_preview, commit=_h_ring_bell_commit)


# ---- manage_request — request / approve / deny / pending (R6.4) -------------
#
# Owns arranging/requesting cover and managing existing requests (NOT the
# read-only availability lookup — that is check_availability).
#   * request  -> request_substitute  (validate_teacher_action + PENDING override)
#   * approve  -> approve_request      (rank >= Academic Master)
#   * deny     -> no timetable_ops deny function exists; returns a structured
#                 not-supported message in both phases.
#   * pending  -> get_pending_requests — effectively READ-ONLY listing. The
#                 preview returns the list DIRECTLY (no commit step, nothing to
#                 confirm); the commit also handles it defensively.


def _h_manage_request_preview(db: Session, user: User, args: dict) -> dict:
    """PREVIEW: validate + summarize (or directly list pending), write NOTHING (R6.4)."""
    from app.models.db_models import ScheduleOverride
    from app.models.enums import OverrideStatus

    action = (args.get("action") or "").lower()

    if action == "request":
        cn = (args.get("class_name") or "").strip()
        if not cn:
            return {
                "error": "missing_parameter", "tool": "manage_request",
                "missing": ["class_name"],
                "message": "Missing required parameter(s): class_name.",
            }
        v = validate_teacher_action(
            db, user, EventType.REQUEST_SUBSTITUTE, class_name=cn,
            subject_code=None, period_number=args.get("period"),
        )
        if not v.ok:
            return {"success": False, "reason": v.reason}
        summary = (
            f"Request a substitute for {v.school_class.name} "
            f"{_period_label(db, v)}."
        )
        return {"success": True, "preview": True, "summary": summary, "tool": "manage_request"}

    if action == "approve":
        req_id = args.get("request_id") or ""
        if not req_id:
            return {
                "error": "missing_parameter", "tool": "manage_request",
                "missing": ["request_id"],
                "message": "Missing required parameter(s): request_id.",
            }
        if user.role.rank < Role.ACADEMIC_MASTER.rank:
            return {"success": False, "reason": "Only Academic Master or higher can approve requests."}
        override = db.get(ScheduleOverride, req_id)
        if not override:
            return {"success": False, "reason": "Request not found."}
        if override.status != OverrideStatus.PENDING:
            return {"success": False, "reason": f"Request is not pending (status: {override.status.value})."}
        return {
            "success": True, "preview": True,
            "summary": f"Approve request {req_id}.", "tool": "manage_request",
        }

    if action == "deny":
        # No deny capability exists in timetable_ops — surface a structured message.
        return {"success": False, "reason": "Denying requests is not supported yet."}

    if action in ("pending", "list"):
        # Read-only listing — return directly, no commit/confirmation needed.
        return get_pending_requests(db)

    return {
        "error": "unknown_action", "tool": "manage_request",
        "message": f"Unknown action '{action}'. Use request, approve, deny, or pending.",
    }


def _h_manage_request_commit(db: Session, user: User, args: dict) -> dict:
    """COMMIT: perform the real DB write via timetable_ops, result unchanged (R6.4).

    Push-on-success only (R11.3): a successful substitute *request* or *approve*
    refreshes the affected class's display via push_class_update. "deny" (not
    supported) and "pending" (read-only listing) cause no state change, so they
    never push. A rejected request/approve never pushes (R11.5); previews never
    reach this path (R11.6). Module-attribute call style keeps monkeypatches
    effective; fire-and-forget, never awaited.

    The affected class name comes from args for "request"; for "approve" it is
    derived from the approved override (request_id -> ScheduleOverride.class).
    The push is best-effort: it fires only when a class name can be resolved.
    """
    from app.models.db_models import ScheduleOverride

    action = (args.get("action") or "").lower()

    if action == "request":
        result = request_substitute(
            db, user, args.get("class_name", ""),
            period_number=args.get("period"), reason=args.get("reason"),
        )
        if result.get("success") is True:
            cn = (args.get("class_name") or "").strip()
            if cn:
                notifier.push_class_update(cn)
        return result

    if action == "approve":
        req_id = args.get("request_id", "")
        result = approve_request(db, user, req_id)
        if result.get("success") is True:
            # Derive the affected class from the approved override (no class_name
            # in args). Best-effort: push only when the class is resolvable.
            override = db.get(ScheduleOverride, req_id) if req_id else None
            if override is not None and override.school_class is not None:
                notifier.push_class_update(override.school_class.name)
        return result

    if action == "deny":
        return {"success": False, "reason": "Denying requests is not supported yet."}
    if action in ("pending", "list"):
        return get_pending_requests(db)

    return {
        "error": "unknown_action", "tool": "manage_request",
        "message": f"Unknown action '{action}'. Use request, approve, deny, or pending.",
    }


register_handler("manage_request", _h_manage_request_preview, commit=_h_manage_request_commit)


# ---- assign_teacher — assign a teacher to a subject in a class (R6.5) -------
#
# `assign_teacher_to_class` performs fuzzy teacher/subject/class lookups, a
# duplicate-assignment check, AND the rank gate together with the write. Its
# only standalone read-only gate is the rank check, so the PREVIEW is
# necessarily LIGHTER: it enforces the rank gate and builds the summary from the
# requested names. The authoritative existence/duplicate validation runs inside
# the commit's `assign_teacher_to_class` call.


def _h_assign_teacher_preview(db: Session, user: User, args: dict) -> dict:
    """PREVIEW: rank check + summary, write NOTHING (R6.5). Lighter by nature."""
    if user.role.rank < Role.ACADEMIC_MASTER.rank:
        return {"success": False, "reason": "Only Academic Master or higher can assign teachers."}
    teacher = (args.get("teacher_name") or "").strip()
    subject = (args.get("subject") or "").strip()
    cn = (args.get("class_name") or "").strip()
    return {
        "success": True, "preview": True,
        "summary": f"Assign {teacher} to teach {subject} in {cn}.",
        "tool": "assign_teacher",
    }


def _h_assign_teacher_commit(db: Session, user: User, args: dict) -> dict:
    """COMMIT: perform the real DB write via timetable_ops, result unchanged (R6.5)."""
    return assign_teacher_to_class(
        db, user, args.get("teacher_name", ""), args.get("subject", ""), args.get("class_name", ""),
    )


register_handler("assign_teacher", _h_assign_teacher_preview, commit=_h_assign_teacher_commit)


# ---- school_event — school-wide events (R6.6, R6.9) -------------------------
#
# event_type dispatch mirrors the legacy mapping:
#   * cancel_day      -> cancel_class_day (class-specific) OR _cancel_school_day
#                        (whole-school when class_name in {all,school,whole school,
#                        everyone,''}); both gate on rank internally.
#   * modify_bell     -> modify_bell_time(slot_label=class_name, minutes, weekday)
#   * cancel_assembly -> modify_bell_time("Assembly", 0, weekday)
#   * holiday /
#     early_closure   -> rank >= Head Master else reject; _create_school_event
#                        (`_create_school_event` has NO internal rank gate, so the
#                        Head-Master check runs in BOTH phases).
# Optional date parsed via date.fromisoformat. Rank checks are replicated in the
# preview so it can reject early and write nothing; the authoritative checks
# still run in commit (inside the timetable_ops functions, or — for holiday/
# early_closure — re-applied here before _create_school_event).

_WHOLE_SCHOOL = {"all", "school", "whole school", "everyone", ""}


def _event_date_suffix(target_date: date | None) -> str:
    """Human-readable ' on <full date>' suffix, empty when the date is today/unset."""
    if target_date is None:
        return ""
    return f" on {target_date.strftime('%A, %d %B %Y')}"


def _school_event_resolve(args: dict) -> tuple[dict | None, dict | None]:
    """Shared preview/commit resolution: normalize event_type, parse date, weekday.

    Returns ``(error, None)`` to stop early (missing conditional param), else
    ``(None, resolved)``.
    """
    et = (args.get("event_type") or "").lower()
    td: date | None = None
    if args.get("date"):
        try:
            td = date.fromisoformat(args["date"])
        except ValueError:
            td = None

    # modify_bell genuinely needs a target duration.
    if et == "modify_bell" and args.get("minutes") in (None, ""):
        return (
            {
                "error": "missing_parameter", "tool": "school_event",
                "missing": ["minutes"],
                "message": "Missing required parameter(s): minutes.",
            },
            None,
        )

    resolved = {
        "event_type": et,
        "class_name": args.get("class_name", ""),
        "minutes": args.get("minutes"),
        "reason": args.get("reason"),
        "target_date": td,
        "weekday": td.weekday() if td else None,
        "week": (args.get("week") or "this").lower(),
        "from_day": _day_to_weekday(args.get("from_day")) if args.get("from_day") else None,
        "to_day": _day_to_weekday(args.get("to_day")) if args.get("to_day") else None,
    }
    return (None, resolved)


def _h_school_event_preview(db: Session, user: User, args: dict) -> dict:
    """PREVIEW: validate (incl. rank gates) + summarize, write NOTHING (R6.6)."""
    err, r = _school_event_resolve(args)
    if err is not None:
        return err

    et = r["event_type"]
    cn = r["class_name"] or ""
    td = r["target_date"]
    on = _event_date_suffix(td)

    if et == "cancel_day":
        if cn.lower() in _WHOLE_SCHOOL:
            if user.role.rank < Role.HEAD_MASTER.rank:
                return {"success": False, "reason": "Only Head Master or System Admin can cancel an entire school day."}
            return {
                "success": True, "preview": True,
                "summary": f"Cancel the entire school day{on}.", "tool": "school_event",
            }
        if user.role.rank < Role.ACADEMIC_MASTER.rank:
            return {"success": False, "reason": "Only Academic Master or higher can cancel entire class days."}
        return {
            "success": True, "preview": True,
            "summary": f"Cancel all of {cn}'s periods{on}.", "tool": "school_event",
        }

    if et == "modify_bell":
        if user.role.rank < Role.ACADEMIC_MASTER.rank:
            return {"success": False, "reason": "Only Academic Master or higher can modify bell times."}
        return {
            "success": True, "preview": True,
            "summary": f"Change the {cn} bell slot to {r['minutes']} minutes{on}.",
            "tool": "school_event",
        }

    if et == "cancel_assembly":
        if user.role.rank < Role.ACADEMIC_MASTER.rank:
            return {"success": False, "reason": "Only Academic Master or higher can modify bell times."}
        return {
            "success": True, "preview": True,
            "summary": f"Cancel assembly{on}.", "tool": "school_event",
        }

    if et == "stop_bell":
        if user.role.rank < Role.ACADEMIC_MASTER.rank:
            return {"success": False, "reason": "Only Academic Master or higher can stop the bell."}
        return {
            "success": True, "preview": True,
            "summary": "Stop/silence the school bell now.", "tool": "school_event",
        }

    if et == "move_day":
        if user.role.rank < Role.ACADEMIC_MASTER.rank:
            return {"success": False, "reason": "Only Academic Master or higher can move a whole day."}
        if r["from_day"] is None or r["to_day"] is None:
            return {
                "error": "missing_parameter", "tool": "school_event",
                "missing": [d for d, v in (("from_day", r["from_day"]), ("to_day", r["to_day"])) if v is None],
                "message": "Missing required parameter(s): from_day and/or to_day.",
            }
        if not cn:
            return {
                "error": "missing_parameter", "tool": "school_event",
                "missing": ["class_name"],
                "message": "Missing required parameter(s): class_name.",
            }
        days = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]
        return {
            "success": True, "preview": True,
            "summary": f"Swap all of {cn}'s {days[r['from_day']]} and {days[r['to_day']]} lessons.",
            "tool": "school_event",
        }

    if et in ("holiday", "early_closure"):
        if user.role.rank < Role.HEAD_MASTER.rank:
            return {"success": False, "reason": "Only Head Master can declare school-wide events."}
        label = f" for {cn}" if cn and cn.lower() not in _WHOLE_SCHOOL else ""
        pretty = et.replace("_", " ").title()
        return {
            "success": True, "preview": True,
            "summary": f"Declare {pretty}{label}{on}.", "tool": "school_event",
        }

    return {
        "error": "unknown_event", "tool": "school_event",
        "message": (
            f"Unknown event '{et}'. Use cancel_day, modify_bell, cancel_assembly, "
            "holiday, or early_closure."
        ),
    }


def _h_school_event_commit(db: Session, user: User, args: dict) -> dict:
    """COMMIT: perform the real DB write via timetable_ops/helpers, result unchanged (R6.6, R6.9).

    Push-on-success only (R11.4, R11.6, R12.1, R12.2, R12.3): each branch emits
    its real-time push ONLY when the underlying op reports `success is True`. A
    falsy result (RBAC/scheduling rejection) never pushes (R11.5); previews never
    reach this commit path (R11.6). School-wide effects use `push_all_update`
    (whole-school cancel + bell cascade, which shifts the whole weekday across
    every class) while a single class cancel targets just that class. Holiday /
    early closure announce via `push_all_notification` carrying the emergency
    indicator (early closure is flagged emergency; a holiday is not). Pushes are
    fire-and-forget via the `notifier.push_*` module attributes (never awaited,
    never raise) so monkeypatched recorders in tests stay effective.
    """
    err, r = _school_event_resolve(args)
    if err is not None:
        return err

    et = r["event_type"]
    cn = r["class_name"] or ""
    td = r["target_date"]
    weekday = r["weekday"]
    week = r.get("week", "this")
    is_next_week = week == "next"

    # Whether this committed event changes the LIVE bell times for *today*, in
    # which case the running scheduler must rebuild today's ring jobs at once so
    # the new times fire immediately (work item F). A change dated for another
    # day — or for next week — only affects that day's midnight rebuild, so we
    # skip the live reschedule.
    def _reschedule_if_today() -> None:
        from app.services import bell_scheduler
        if is_next_week:
            return
        if td is None or td == date.today():
            bell_scheduler.reschedule_today()

    if et == "cancel_day":
        if cn.lower() in _WHOLE_SCHOOL:
            # Whole-school day cancellation affects every class (R12.1).
            result = _cancel_school_day(db, user, td, r["reason"])
            if result.get("success") is True:
                _reschedule_if_today()
                notifier.push_all_update()
            return result
        # Single class cancellation is class-targeted (R11/R12 intent).
        result = cancel_class_day(db, user, cn, td, r["reason"])
        if result.get("success") is True:
            notifier.push_class_update(cn)
        return result

    if et == "modify_bell":
        # Bell-slot duration change cascades across the whole weekday, so every
        # class for that weekday is affected -> push_all_update (R11.4). The live
        # bell rings are also rescheduled immediately when the change is for today.
        # Scope-correct (work item J): a next-week change is committed to the
        # next-week tables WITHOUT a live push/reschedule.
        result = modify_bell_time(db, user, cn, r["minutes"], weekday, r["reason"], week=week)
        if result.get("success") is True and not is_next_week:
            _reschedule_if_today()
            notifier.push_all_update()
            notifier.push_bell_update()
        return result

    if et == "cancel_assembly":
        # cancel_assembly is a modify_bell under the hood (it shifts the whole
        # day), so it pushes school-wide just like modify_bell (R11.4) and
        # reschedules the live rings when it applies to today (current week only).
        result = modify_bell_time(
            db, user, "Assembly", 0, weekday, r["reason"] or "Assembly cancelled", week=week,
        )
        if result.get("success") is True and not is_next_week:
            _reschedule_if_today()
            notifier.push_all_update()
            notifier.push_bell_update()
        return result

    if et == "stop_bell":
        if user.role.rank < Role.ACADEMIC_MASTER.rank:
            return {"success": False, "reason": "Only Academic Master or higher can stop the bell."}
        result = silence_bell(db, user, r["reason"])
        if result.get("success") is True:
            from app.services import bell_scheduler
            try:
                bell_scheduler.stop_bell()
            except Exception:
                pass
            notifier.push_bell_stop()
        return result

    if et == "move_day":
        if user.role.rank < Role.ACADEMIC_MASTER.rank:
            return {"success": False, "reason": "Only Academic Master or higher can move a whole day."}
        today = date.today()
        ws = today - timedelta(days=today.weekday())
        if is_next_week:
            ws += timedelta(days=7)
        result = swap_class_days(db, user, cn, r["from_day"], r["to_day"], week_start=ws)
        if result.get("success") is True and not is_next_week:
            notifier.push_class_update(cn)
        return result

    if et in ("holiday", "early_closure"):
        if user.role.rank < Role.HEAD_MASTER.rank:
            return {"success": False, "reason": "Only Head Master can declare school-wide events."}
        result = _create_school_event(db, user, et, cn, td, r["reason"])
        if result.get("success") is True:
            # early_closure is an emergency; a holiday is a routine notice
            # (R12.3 — the emergency indicator is passed through). Use the
            # event's reason/message as the notification text (R12.2).
            emergency = et == "early_closure"
            message = r["reason"] or result.get("message") or et.replace("_", " ").title()
            notifier.push_all_notification(message, emergency=emergency)
        return result

    return {
        "error": "unknown_event", "tool": "school_event",
        "message": (
            f"Unknown event '{et}'. Use cancel_day, modify_bell, cancel_assembly, "
            "holiday, or early_closure."
        ),
    }


register_handler("school_event", _h_school_event_preview, commit=_h_school_event_commit)


# ════════════════════════════════════════════════════════════════
#  CONFIRM_ACTION — Phase-2 commit path (Task 4.10)
# ════════════════════════════════════════════════════════════════
#
# `confirm_action` is the CONTROL tool that turns a stored Phase-1 preview into a
# real DB write. It follows the design's "Thrust 1.B.2 — Two-phase
# preview/confirm" `confirm_action_handler` pseudocode (R6.8, R6.9, R6.11, R6.13):
#
#   1. consume the PendingAction scoped to this conversation. `consume` is
#      one-shot and TTL-checked, so an unknown, expired, or already-applied
#      `pending_id` returns None -> we return a safe `no_pending_action` error
#      and commit NOTHING (R6.11, R6.13). This is what makes the commit
#      idempotent: a repeat confirm of the same id changes nothing.
#   2. otherwise look up the stored write tool's COMMIT callable
#      (`TOOL_SPECS[pa.tool_name]["commit"]`) and call it with the validated
#      `pa.args` to perform the single real DB write, returning its result
#      unchanged (R6.9). A missing/None commit callable is guarded defensively.
#
# confirm_action has NO `commit` slot of its own — it *is* the commit trigger —
# so `execute_tool`'s write-detection (`"commit" in spec`) already excludes it
# from the preview-storing path; it is never treated as a write-preview.
#
# Reading the right conversation's pending action: the handler needs the
# `conversation_id`, but the (db, user, args) handler signature carries no such
# parameter. `execute_tool` already accepts `conversation_id`, so the simplest,
# fully-testable approach is ARG INJECTION: for `tool_name == "confirm_action"`,
# `execute_tool` writes the resolved conversation id into `args["conversation_id"]`
# before dispatch. The handler then reads it back out. This keeps the seam
# explicit and avoids a module-level contextvar (which would be harder to test).

def _h_confirm_action(db: Session, user: User, args: dict) -> dict:
    """COMMIT (Phase 2): consume the stored preview and run its write (R6.8, R6.9).

    Signature ``(db, user, args) -> dict``. ``args`` must carry both ``pending_id``
    (the preview token) and ``conversation_id`` (injected by ``execute_tool`` so the
    correct conversation's pending action is consumed).

    Returns the committed write's result unchanged on success (R6.9). Returns a
    safe ``no_pending_action`` error — committing nothing — when the id is unknown,
    expired, or already applied (R6.11, R6.13).
    """
    conversation_id = args.get("conversation_id") or _DEFAULT_CONVERSATION_ID
    pending_id = args.get("pending_id")

    # Deterministic-confirm support (work item C): a small model cannot reliably
    # echo an opaque pending_id when the user simply says "yes". When no
    # pending_id is supplied, default to the most recent pending action for this
    # conversation so the latest preview commits cleanly.
    if not pending_id:
        latest_pa = pending_actions.latest(conversation_id)
        if latest_pa is not None:
            pending_id = latest_pa.pending_id

    pa = pending_actions.consume(conversation_id, pending_id)
    if pa is None:
        # Unknown / expired / already-applied -> commit nothing, safe error.
        return {
            "error": "no_pending_action",
            "message": "That action expired or was already applied. Nothing was changed.",
        }  # R6.11, R6.13

    spec = TOOL_SPECS.get(pa.tool_name) or {}
    commit = spec.get("commit")
    if commit is None:
        # Defensive guard: a stored preview should always map to a write tool with
        # a commit callable. If not, fail safe without raising (executor stays total).
        return {
            "error": "no_commit_handler",
            "tool": pa.tool_name,
            "message": "That action can no longer be completed.",
        }

    # Perform the single real DB write and return its result unchanged (R6.9).
    # The notification push on commit is wired separately (task 9.x), not here.
    return commit(db, user, pa.args)


# confirm_action has no `commit` slot — it IS the commit trigger, registered as a
# plain control handler.
register_handler("confirm_action", _h_confirm_action)


# ════════════════════════════════════════════════════════════════
#  NEW CAPABILITIES
# ════════════════════════════════════════════════════════════════

def _ring_bell_manual(db, user, pattern):
    from app.models.db_models import CommandLog
    from app.models.enums import CommandResult, EventType
    db.add(CommandLog(user_id=user.id, raw_text=f"manual bell ({pattern})", interpreted_tool=EventType.MANUAL_RING.value, result=CommandResult.SUCCESS))
    db.commit()
    if settings.MQTT_ENABLED:
        try:
            import paho.mqtt.publish as publish
            publish.single(f"{settings.MQTT_TOPIC_PREFIX}/bell/ring", json.dumps({"pattern":pattern,"source":"manual","user":user.display_name}), hostname=settings.MQTT_HOST, port=settings.MQTT_PORT)
            return {"success":True,"message":f"Bell rung ({pattern.lower()} pattern). Signal sent."}
        except Exception as e:
            return {"success":True,"message":f"Bell logged ({pattern.lower()}). MQTT failed: {e}"}
    return {"success":True,"message":f"Bell ring logged ({pattern.lower()}). MQTT disabled — no physical signal."}

def _create_school_event(db, user, event_type, class_name, target_date, reason):
    from app.models.db_models import ScheduleOverride, SchoolClass, CommandLog
    from app.models.enums import EventType, OverrideStatus, CommandResult
    from sqlalchemy import select
    ev_map = {"holiday":EventType.DECLARE_HOLIDAY,"early_closure":EventType.EARLY_CLOSURE,"assembly_insert":EventType.ASSEMBLY_INSERT}
    ev = ev_map.get(event_type)
    if not ev: return {"error":f"Unknown event: {event_type}"}
    day = target_date or date.today()
    cid = None
    label = "School-wide"
    if class_name:
        c = db.scalar(select(SchoolClass).where(SchoolClass.name.ilike(f"%{class_name.strip()}%")))
        if c: cid = c.id; label = c.name
    o = ScheduleOverride(event_type=ev, status=OverrideStatus.APPLIED, target_date=day, class_id=cid, message=reason or event_type.replace("_"," ").title(), created_by=user.id)
    db.add(o)
    db.add(CommandLog(user_id=user.id, raw_text=f"event:{event_type} {label} {day}", interpreted_tool=ev.value, result=CommandResult.SUCCESS))
    db.commit()
    return {"success":True,"message":f"{event_type.replace('_',' ').title()} for {label} on {day.isoformat()} — applied."}


def _cancel_school_day(db, user, target_date, reason):
    """Cancel ALL periods for ALL classes on a given date."""
    from app.models.db_models import ActiveWeekTimetable, SchoolClass, CommandLog
    from app.models.enums import CommandResult, EventType
    from app.services.timetable_ops import _get_week_start, PeriodStatus
    from sqlalchemy import select

    if user.role.rank < Role.HEAD_MASTER.rank:
        return {"success": False, "reason": "Only Head Master or System Admin can cancel an entire school day."}

    day = target_date or date.today()
    weekday = day.weekday()
    if weekday > 4:
        return {"success": False, "reason": "Selected date is a weekend — no classes to cancel."}

    week_start = _get_week_start(day)

    # Update ALL periods for this weekday to CANCELLED
    periods = db.scalars(
        select(ActiveWeekTimetable).where(
            ActiveWeekTimetable.week_start_date == week_start,
            ActiveWeekTimetable.weekday == weekday,
            ActiveWeekTimetable.status == PeriodStatus.NORMAL,
        )
    ).all()

    from datetime import datetime as dt
    cancelled = 0
    for p in periods:
        p.status = PeriodStatus.CANCELLED
        p.reason = reason or "School day cancelled"
        p.modified_by = user.id
        p.modified_at = dt.now()
        cancelled += 1

    db.add(CommandLog(user_id=user.id, raw_text=f"cancel school day {day.isoformat()}", interpreted_tool=EventType.DECLARE_HOLIDAY.value, result=CommandResult.SUCCESS))
    db.commit()

    return {"success": True, "message": f"Entire school day cancelled for {day.strftime('%A, %d %B %Y')}. {cancelled} periods marked as cancelled. Reason: {reason or 'Not specified'}"}


# ════════════════════════════════════════════════════════════════
#  STREAMING AGENTIC LOOP
# ════════════════════════════════════════════════════════════════
#
# Pure model-driven tool selection (Decision D1, R1.1/R1.2). The keyword
# fallback (`_detect_fallback_tool` / `_extract_day`) and the iteration-1
# fallback block have been DELETED — accuracy now comes solely from the tool
# catalogue + the re-engineered system prompt. The loop never routes tools by
# keyword; it dispatches exactly the tool calls the model emits.

@dataclass
class StreamEvent:
    type: str
    content: str = ""
    tool_name: str = ""
    tool_args: dict = field(default_factory=dict)
    tool_result: dict = field(default_factory=dict)


# Affirmative phrases that deterministically confirm a pending preview (work
# item C). A small model will not round-trip an opaque pending_id, so when the
# user clearly agrees and a pending action exists for the conversation, the agent
# commits the latest preview directly without another model round-trip.
_AFFIRMATIVE = {
    "yes", "yeah", "yep", "yup", "y", "ok", "okay", "sure", "confirm", "confirmed",
    "proceed", "go ahead", "go", "do it", "apply", "approve", "approved",
    "yes please", "ok do it", "go for it", "absolutely", "correct", "right",
    "ndiyo", "sawa",  # Swahili: yes / okay (school is in Tanzania)
}

# Affirmative tokens/phrases that, when present in a SHORT message with no
# negation or fresh-command words, signal confirmation (e.g. "yeah just do it",
# "ok go ahead and do that", "yes proceed").
_AFFIRMATIVE_WORDS = {
    "yes", "yeah", "yep", "yup", "ok", "okay", "sure", "confirm", "confirmed",
    "proceed", "apply", "approve", "approved", "absolutely", "correct",
    "ndiyo", "sawa", "yebo",
}
_AFFIRMATIVE_PHRASES = ("do it", "go ahead", "go for it", "please do", "go on")

# Words that mean "no" / "stop" — never auto-confirm if any is present.
# (Checked inline in _is_affirmative as word/phrase matches.)

# Verbs/nouns that signal a NEW request rather than a confirmation of the pending
# preview — if present we let the model handle it instead of auto-committing.
_NEW_COMMAND_WORDS = (
    "cancel", "postpone", "swap", "extend", "shorten", "change", "move",
    "show", "list", "what", "who", "when", "where", "which", "how",
    "assign", "ring", "schedule", "timetable", "status", "history",
    "announce", "notify", "substitute", "holiday", "closure", "delay",
)


def _contains_markdown_table(content: str) -> bool:
    """True if the text contains a markdown table (≥2 lines starting with '|').

    A content-only assistant turn never legitimately contains a table — the
    deterministic formatter renders every real table in code — so a table here
    means the model fabricated schedule data without calling a tool.
    """
    if not content or "|" not in content:
        return False
    pipe_lines = [ln for ln in content.split("\n") if ln.lstrip().startswith("|")]
    return len(pipe_lines) >= 2


def _strip_history_tables(content: str) -> str:
    """Remove markdown tables from a past assistant message.

    A rendered timetable/staff/bell table is large; when it is fed back as
    conversation history (and truncated mid-table), the small model IMITATES it —
    free-typing its own (hallucinated, truncated) table instead of calling the
    tool. We DROP the table rows entirely (no placeholder marker, since the model
    would copy a marker verbatim) and keep only the surrounding prose. The model
    then calls the tool again → the deterministic formatter renders the correct
    table. Also shrinks the prompt (faster).
    """
    if not content or "|" not in content:
        return content
    kept = [ln for ln in content.split("\n") if not ln.lstrip().startswith("|")]
    # Collapse the blank lines left behind by removed tables.
    text = "\n".join(kept)
    while "\n\n\n" in text:
        text = text.replace("\n\n\n", "\n\n")
    return text.strip()


def _is_affirmative(message: str) -> bool:
    """True if the message clearly confirms a pending preview (work item C).

    Accepts both whole-message confirmations ("yes", "go ahead") and short
    natural confirmations that merely *contain* an affirmative ("yeah just do
    it", "ok proceed"). It deliberately does NOT auto-confirm when the message
    contains a negation ("no, not that") or a fresh-command word ("yes but cancel
    period 3 instead", "yes show me Form 2C") — those fall through to the model so
    a new request is never mistaken for a confirmation.
    """
    norm = re.sub(r"[^\w\s]", "", (message or "").strip().lower())
    norm = re.sub(r"\s+", " ", norm).strip()
    if not norm:
        return False
    # Exact whole-message match (handles "y", "ok", "go", etc.).
    if norm in _AFFIRMATIVE:
        return True
    words = norm.split(" ")
    # A confirmation is short; longer messages are usually fresh instructions.
    if len(words) > 6:
        return False
    neg_words = {"no", "not", "dont", "nope", "never", "abort", "undo", "wait", "stop"}
    neg_phrases = ("cancel that", "hold on", "not that", "don t")
    if any(w in neg_words for w in words) or any(p in norm for p in neg_phrases):
        return False
    if any(cmd in words for cmd in _NEW_COMMAND_WORDS):
        return False
    return any(w in _AFFIRMATIVE_WORDS for w in words) or any(p in norm for p in _AFFIRMATIVE_PHRASES)


async def run_agent(
    db: Session,
    user: User,
    message: str,
    history: list[dict] | None = None,
    *,
    conversation_id: str | None = None,
) -> AsyncGenerator[StreamEvent, None]:
    """Bounded, pure model-driven agent loop (Thrust 1.D).

    Keeps the async-generator / ``StreamEvent`` contract intact so ``api/chat.py``
    is untouched. There is NO keyword fallback and NO retry/self-correction
    (R1.1, R1.2, R4.6) — tool selection is entirely the model's. ``conversation_id``
    scopes the two-phase preview/confirm flow: it is threaded into every
    ``execute_tool`` call so a write preview's ``PendingAction`` (and the eventual
    ``confirm_action`` commit) belongs to this chat (R6.7, R6.8).

    The loop is a simple bounded dispatcher with no special confirm branch — a
    write tool call returns a ``needs_confirmation`` preview which is just a normal
    ``tool_result`` here; the model then produces assistant text asking the user to
    confirm, which streams as content (Thrust 1.B.2).
    """
    yield StreamEvent(type="thinking")

    # ── Deterministic confirm (work item C) ─────────────────────────────
    # If the user clearly agrees and a validated preview is waiting for this
    # conversation, commit it directly. This bypasses the model entirely so the
    # 3B model never has to echo an opaque pending_id (which it cannot do
    # reliably). The commit goes through execute_tool's confirm_action path, so
    # the same one-shot/TTL/idempotency guarantees and push-on-commit wiring
    # apply.
    if conversation_id and _is_affirmative(message) and pending_actions.has_pending(conversation_id):
        yield StreamEvent(type="tool_call", tool_name="confirm_action", tool_args={})
        result = execute_tool(db, user, "confirm_action", {}, conversation_id=conversation_id)
        yield StreamEvent(type="tool_result", tool_name="confirm_action", tool_result=result)
        reply = result.get("message") or "Done — the change has been applied."
        words = reply.split(" ")
        for i, word in enumerate(words):
            yield StreamEvent(type="token", content=word + (" " if i < len(words) - 1 else ""))
            await asyncio.sleep(0.02)
        yield StreamEvent(type="done")
        return

    system_prompt = build_system_prompt(db, user)
    messages = [{"role": "system", "content": system_prompt}]
    if history:
        for h in history[-6:]:
            # Strip rendered tables from prior ASSISTANT turns so the model does
            # not imitate (and hallucinate/truncate) them instead of calling the
            # tool. User turns are passed through. Skip assistant turns that are
            # left empty (they were pure data) so there is nothing to copy.
            content = h["content"]
            if h["role"] == "assistant":
                content = _strip_history_tables(content)
                if not content.strip():
                    continue
            messages.append({"role": h["role"], "content": content[:500]})

    # ── Live date & time (work item B) ──────────────────────────────────
    # Inject the current clock as a short line PREPENDED to the user message —
    # i.e. AFTER the cached system+tools prefix — so the model always knows
    # "now" without the volatile minute-precision time ever entering the system
    # prompt (which would break llama.cpp's prompt-prefix cache and reintroduce
    # the ~145 s reprocess). Only ~20 uncached tail tokens are added.
    clock_line = datetime.now().strftime("Current date & time: %a, %d %b %Y %H:%M")
    messages.append({"role": "user", "content": f"[{clock_line}]\n{message}"})

    for _ in range(settings.LLM_MAX_TOOL_ITERATIONS):
        try:
            response = await _call_llm(messages, use_tools=True)
        except ContextOverflowError:
            yield StreamEvent(type="error", content="Conversation too long. Please start a new chat.")  # R4.3
            return
        except Exception:
            yield StreamEvent(type="error", content="Could not reach the language model. Please try again.")  # R4.4
            return

        # Defensive: a malformed/empty response maps to a single generic error (R4.4).
        choice = (response.get("choices") or [{}])[0] if response else {}
        msg = choice.get("message") if isinstance(choice, dict) else None
        if not msg:
            yield StreamEvent(type="error", content="Could not reach the language model. Please try again.")
            return

        tool_calls = msg.get("tool_calls") or []
        if tool_calls:
            rendered: list[str] = []
            for tc in tool_calls:
                fn = tc.get("function", {})
                tn = fn.get("name", "")
                try:
                    ta = json.loads(fn.get("arguments", "{}"))
                except Exception:
                    ta = {}
                yield StreamEvent(type="tool_call", tool_name=tn, tool_args=ta)
                result = execute_tool(db, user, tn, ta, conversation_id=conversation_id)
                yield StreamEvent(type="tool_result", tool_name=tn, tool_result=result)
                # Deterministic rendering of tabular query results (work item A):
                # the 3B model cannot be trusted to retype a timetable/staff list/
                # history without dropping or hallucinating rows, so when a query
                # tool returns tabular data we render the markdown table in code.
                md = format_query_result(tn, ta, result, user)
                if md:
                    rendered.append(md)
                messages.append({"role": "assistant", "content": msg.get("content", ""), "tool_calls": [tc]})
                messages.append({"role": "tool", "tool_call_id": tc.get("id", ""), "content": json.dumps(_sanitize_result_for_model(result), default=str)})

            # If a tabular result was rendered, show it verbatim and finish — a
            # single model round-trip total. The rendered markdown already leads
            # with a deterministic answer sentence for focused (subject/period)
            # results (built in code in formatting.py), so the user gets a direct
            # answer AND an exact table without a second, latency-doubling model
            # call. For non-tabular results (a {"message": ...} / error) we fall
            # through to let the model phrase a short reply.
            if rendered:
                text = "\n\n".join(rendered)
                words = text.split(" ")
                for i, word in enumerate(words):
                    yield StreamEvent(type="token", content=word + (" " if i < len(words) - 1 else ""))
                    await asyncio.sleep(0.01)
                yield StreamEvent(type="done")
                return

            # No table to render, but a single QUERY tool returned a plain
            # human-readable {"message": ...} (e.g. "There is no Mathematics …",
            # "No timetable found", weekend prompt). Stream it directly so even a
            # "No" answer costs ONE model call, not two. Errors and multi-tool
            # turns still fall through to a model reply.
            if len(tool_calls) == 1 and isinstance(result, dict) and result.get("message") and not result.get("error"):
                spec = TOOL_SPECS.get(tn) or {}
                is_query = "commit" not in spec and tn != "confirm_action"
                if is_query:
                    msg_text = str(result["message"])
                    words = msg_text.split(" ")
                    for i, word in enumerate(words):
                        yield StreamEvent(type="token", content=word + (" " if i < len(words) - 1 else ""))
                        await asyncio.sleep(0.02)
                    yield StreamEvent(type="done")
                    return

            continue  # R1.4 — feed tool results back and let the model continue

        # Content-only response: stream verbatim, word-by-word, then finish (R1.3).
        content = msg.get("content", "")
        # A content-only turn means NO tool was called. The deterministic
        # formatter renders ALL real tables in code, so any markdown table the
        # model emits here is fabricated (hallucinated schedule data). Never show
        # it — replace with a nudge to ask for the live data via a tool.
        if content and _contains_markdown_table(content):
            content = (
                "I can only share schedule details straight from the live timetable. "
                "Could you ask me to show it — for example, “show my timetable for tomorrow” "
                "or “what are my periods on Tuesday?”."
            )
        if content:
            words = content.split(" ")
            for i, word in enumerate(words):
                yield StreamEvent(type="token", content=word + (" " if i < len(words) - 1 else ""))
                await asyncio.sleep(0.02)
        else:
            yield StreamEvent(type="token", content="I wasn't able to process that. Could you rephrase?")
        yield StreamEvent(type="done")
        return

    # Iteration cap reached — exactly ONE error event, no final response, no retry
    # (R4.1, R4.2, R4.6).
    yield StreamEvent(type="error", content="I couldn't complete that in time. Please rephrase or try again.")


async def run_agent_simple(
    db: Session,
    user: User,
    message: str,
    history: list[dict] | None = None,
    *,
    conversation_id: str | None = None,
) -> str:
    full = ""
    async for ev in run_agent(db, user, message, history, conversation_id=conversation_id):
        if ev.type == "token": full += ev.content
        elif ev.type == "error": return f"Error: {ev.content}"
    return full.strip()


class ContextOverflowError(Exception):
    """Raised when a model call fails because the conversation exceeds the
    model's context window.

    Classified inside ``_call_llm`` (Thrust 1.D) from the response body / error
    text so ``run_agent`` can branch on the exception TYPE rather than
    string-sniffing the message (R4.3 vs R4.4).
    """


# Substrings that mark a context-window/overflow failure (case-insensitive).
_CONTEXT_OVERFLOW_MARKERS = ("context", "exceed", "too long", "n_ctx", "maximum context")


def _is_context_overflow(text: str) -> bool:
    """True if ``text`` looks like a context-length/overflow error."""
    low = (text or "").lower()
    return any(marker in low for marker in _CONTEXT_OVERFLOW_MARKERS)


async def _call_llm(messages, use_tools=True):
    """Call the configured OpenAI-compatible chat endpoint.

    Reads ``settings.LLM_MODEL`` and ``settings.LLM_TEMPERATURE`` AT CALL TIME on
    every invocation so an admin Model_Registry switch takes effect immediately
    (R10.1, R10.3, R10.4).

    Failure classification (R4.3/R4.4): on a non-200 response, or any transport /
    JSON decoding failure, the error text is inspected — if it mentions a
    context-length/overflow condition a ``ContextOverflowError`` is raised,
    otherwise a generic ``Exception`` is raised. This keeps the overflow-vs-generic
    decision OUT of ``run_agent``.
    """
    url = f"{settings.OLLAMA_BASE_URL}/v1/chat/completions"
    payload: dict[str, Any] = {"model": settings.LLM_MODEL, "messages": messages, "temperature": settings.LLM_TEMPERATURE, "stream": False}
    if use_tools: payload["tools"] = TOOLS
    try:
        async with httpx.AsyncClient(timeout=settings.LLM_REQUEST_TIMEOUT) as client:
            resp = await client.post(url, json=payload)
            if resp.status_code != 200:
                body = resp.text[:500]
                detail = f"LLM returned {resp.status_code}: {body[:200]}"
                if _is_context_overflow(body):
                    raise ContextOverflowError(detail)
                raise Exception(detail)
            return resp.json()
    except ContextOverflowError:
        raise
    except Exception as exc:
        # Transport error (connection refused/timeout) or JSON decode failure.
        # Re-classify by message text so an overflow surfaced as a transport-ish
        # error still maps to ContextOverflowError (R4.3); everything else is
        # generic (R4.4).
        if _is_context_overflow(str(exc)):
            raise ContextOverflowError(str(exc)) from exc
        raise
